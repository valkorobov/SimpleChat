package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"math/rand/v2"
	"net"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"strings"
	"time"

	"github.com/google/uuid"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/trace"

	"simplechat/chat-read/internal/query"
	"simplechat/chat-read/probe"
)

type endpoint struct {
	service, origin, path, token string
}

type Resolver struct {
	identityOrigin string
	session        endpoint
	client         *http.Client
	onRetry        func(string)
	onFailure      func(context.Context, string)
}

func validOrigin(raw string) bool {
	u, err := url.Parse(raw)
	return err == nil && (u.Scheme == "http" || u.Scheme == "https") &&
		u.Hostname() != "" && u.User == nil && (u.EscapedPath() == "" || u.EscapedPath() == "/") &&
		!strings.ContainsAny(raw, "?#")
}

var (
	tokenFormat = regexp.MustCompile(`^[!-~]{32,}$`)
	codeFormat  = regexp.MustCompile(`^[a-z][a-z0-9_]{0,127}$`)
)

// Keep credentials scoped to an exact destination even on a 307 or 308.
func noRedirect(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }

func NewResolver(identityURL, identityToken string, onRetry func(string), onFailure func(context.Context, string)) (*Resolver, error) {
	if !validOrigin(identityURL) ||
		!tokenFormat.MatchString(identityToken) {
		return nil, errors.New("invalid RPC origin or token")
	}
	origin := strings.TrimSuffix(identityURL, "/")
	dest := endpoint{"identity", origin, "/internal/resolve", identityToken}
	switch os.Getenv("SIMPLECHAT_SESSION_OWNER") {
	case "", "identity":
	case "session":
		url, token := env("SIMPLECHAT_SESSION_URL", "http://session:8000"), os.Getenv("SIMPLECHAT_SESSION_RPC_KEY")
		if !validOrigin(url) || !tokenFormat.MatchString(token) || token == identityToken ||
			token == os.Getenv("SIMPLECHAT_INBOX_RPC_KEY") || token == os.Getenv("SIMPLECHAT_CHAT_WRITE_PROFILE_RPC_KEY") {
			return nil, errors.New("invalid Session RPC configuration")
		}
		dest = endpoint{"session", strings.TrimSuffix(url, "/"), "/internal/resolve", token}
	default:
		return nil, errors.New("invalid SIMPLECHAT_SESSION_OWNER")
	}
	return &Resolver{
		identityOrigin: origin,
		session:        dest,
		client: &http.Client{
			Transport: &http.Transport{
				DialContext:         (&net.Dialer{Timeout: time.Second}).DialContext,
				TLSHandshakeTimeout: time.Second,
				MaxIdleConnsPerHost: 16,
				MaxConnsPerHost:     100,
				IdleConnTimeout:     90 * time.Second,
			},
			CheckRedirect: noRedirect,
		},
		onRetry:   onRetry,
		onFailure: onFailure,
	}, nil
}

func (r *Resolver) Close() { r.client.CloseIdleConnections() }

// Both attempts and the intervening jitter share the same deadline. A request
// marking user activity must never be replayed after an ambiguous failure.
func (r *Resolver) post(ctx context.Context, dest endpoint, input any, retryable bool) ([]byte, error) {
	ctx, cancel := context.WithTimeout(ctx, 4*time.Second)
	defer cancel()
	payload, err := json.Marshal(input)
	if err != nil {
		return nil, unavailable("service_unavailable")
	}
	for attempt := 0; attempt < 2; attempt++ {
		status, body, err := r.attempt(ctx, dest, payload)
		if attempt == 0 && retryable && ctx.Err() == nil &&
			(err != nil || status == 502 || status == 503 || status == 504) {
			if r.onRetry != nil {
				r.onRetry(dest.service)
			}
			select {
			case <-time.After(50*time.Millisecond + rand.N(50*time.Millisecond)):
				continue
			case <-ctx.Done():
			}
		}
		if err != nil {
			break
		}
		switch status {
		case http.StatusOK:
			if json.Valid(body) {
				return body, nil
			}
		case 400, 401, 403, 404, 409, 422:
			var public query.Error
			if json.Unmarshal(body, &public) == nil && codeFormat.MatchString(public.Code) {
				public.Status = status
				return nil, &public
			}
		}
		break
	}
	if r.onFailure != nil {
		r.onFailure(ctx, "http."+dest.service)
	}
	return nil, unavailable("service_unavailable")
}

func (r *Resolver) attempt(ctx context.Context, dest endpoint, payload []byte) (int, []byte, error) {
	ctx, span := otel.Tracer("simplechat").Start(ctx, "POST "+dest.path,
		trace.WithSpanKind(trace.SpanKindClient),
		trace.WithAttributes(attribute.String("server.address", dest.service), attribute.String("http.request.method", "POST")))
	defer span.End()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, dest.origin+dest.path, bytes.NewReader(payload))
	if err != nil {
		return 0, nil, err
	}
	req.Header.Set("X-Internal-Token", dest.token)
	req.Header.Set("Content-Type", "application/json")
	if id := probe.TraceID(ctx); id != "" && dest.path == "/internal/resolve" {
		req.Header.Set("X-Load-Trace", id)
	}
	propagation.TraceContext{}.Inject(ctx, propagation.HeaderCarrier(req.Header))
	resp, err := r.client.Do(req)
	if err != nil {
		span.SetStatus(codes.Error, "")
		return 0, nil, err
	}
	defer resp.Body.Close()
	span.SetAttributes(attribute.Int("http.response.status_code", resp.StatusCode))
	// Directory exports contain up to 250 display names with up to 80 Unicode
	// code points each. Allow full JSON escaping only for this paginated RPC.
	maxMetadata := int64(64 << 10)
	if dest.path == "/internal/profiles/export" {
		maxMetadata = 512 << 10
	} else if dest.path == "/internal/realtime/peers" {
		// Chat returns all visible direct chats in a single map.
		maxMetadata = 64 << 20
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, maxMetadata+1))
	if resp.StatusCode >= 500 || int64(len(body)) > maxMetadata || err != nil {
		span.SetStatus(codes.Error, "")
	}
	if int64(len(body)) > maxMetadata {
		body = nil
	}
	return resp.StatusCode, body, err
}

func unavailable(code string) error {
	return &query.Error{Code: code, Status: http.StatusServiceUnavailable}
}

func (r *Resolver) ResolveSession(ctx context.Context, input sessionRequest) (string, error) {
	body, err := r.post(ctx, r.session, input, !input.Activity)
	if err != nil {
		return "", err
	}
	var session struct {
		AccountID  string          `json:"account_id"`
		SessionID  string          `json:"session_id"`
		Client     string          `json:"client"`
		Generation *int            `json:"generation"`
		CreatedAt  *time.Time      `json:"created_at"`
		ExpiresAt  *time.Time      `json:"access_expires_at"`
		ActivityAt *time.Time      `json:"last_user_activity_at"`
		RevokedAt  json.RawMessage `json:"revoked_at"`
	}
	if json.Unmarshal(body, &session) != nil || !canonicalID(session.AccountID) ||
		session.SessionID != input.ExpectedID || session.Client != input.Client ||
		session.Generation == nil || session.CreatedAt == nil || session.ExpiresAt == nil ||
		session.ActivityAt == nil || string(session.RevokedAt) != "null" {
		return "", unavailable("service_unavailable")
	}
	return session.AccountID, nil
}

func canonicalID(s string) bool {
	id, err := uuid.Parse(s)
	return err == nil && id.String() == s
}

// Authenticate validates transport credentials before resolving a session.
func (r *Resolver) Authenticate(req *http.Request, origin string) (string, error) {
	input, err := session(req, origin)
	if err != nil {
		return "", err
	}
	return r.ResolveSession(req.Context(), input)
}

// ProfileSnapshot always sends the separately scoped key to Identity's
// snapshot endpoint. It never uses the session credential for this RPC.
func (r *Resolver) ProfileSnapshot(ctx context.Context, key string, ids []string) ([]byte, error) {
	dest := endpoint{"identity", r.identityOrigin, "/internal/profiles/snapshot", key}
	return r.post(ctx, dest, map[string][]string{"ids": ids}, true)
}

// ProfileLookup and ProfileExport stay on Identity even when session checks
// move to the Go resolver. Only the public directory holds the required key.
func (r *Resolver) ProfileLookup(ctx context.Context, key string, lookup map[string]string) ([]byte, error) {
	dest := endpoint{"identity", r.identityOrigin, "/internal/profiles/lookup", key}
	return r.post(ctx, dest, lookup, true)
}

func (r *Resolver) ProfileExport(ctx context.Context, key string, after *uuid.UUID) ([]byte, error) {
	dest := endpoint{"identity", r.identityOrigin, "/internal/profiles/export", key}
	return r.post(ctx, dest, map[string]*uuid.UUID{"after": after}, true)
}

// PresencePeers routes independently of session resolution and labels retries
// and spans with the service that actually performed the access check.
func (r *Resolver) PresencePeers(ctx context.Context, owner, chatOrigin, key, account string) ([]byte, error) {
	if (owner != "chat" && owner != "chat-read") || !validOrigin(chatOrigin) || !tokenFormat.MatchString(key) {
		return nil, unavailable("service_unavailable")
	}
	dest := endpoint{owner, strings.TrimSuffix(chatOrigin, "/"), "/internal/realtime/peers", key}
	return r.post(ctx, dest, map[string]string{"account_id": account}, true)
}

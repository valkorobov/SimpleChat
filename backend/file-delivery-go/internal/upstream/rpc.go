// Package upstream provides the private Identity, Chat and S3 clients.
package upstream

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

	"simplechat/file-delivery/internal/delivery"
)

type endpoint struct {
	service, origin, path, token string
}

type Resolver struct {
	session, chat endpoint
	client        *http.Client
	onRetry       func(string)
	onFailure     func(context.Context, string)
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

func NewResolver(identityURL, chatURL, identityToken, chatToken string, onRetry func(string), onFailure func(context.Context, string)) (*Resolver, error) {
	if !validOrigin(identityURL) || !validOrigin(chatURL) ||
		!tokenFormat.MatchString(identityToken) || !tokenFormat.MatchString(chatToken) {
		return nil, errors.New("invalid RPC origin or token")
	}
	dest := endpoint{"identity", strings.TrimSuffix(identityURL, "/"), "/internal/resolve", identityToken}
	switch os.Getenv("SIMPLECHAT_SESSION_OWNER") {
	case "", "identity":
	case "session":
		url, token := os.Getenv("SIMPLECHAT_SESSION_URL"), os.Getenv("SIMPLECHAT_SESSION_RPC_KEY")
		if url == "" {
			url = "http://session:8000"
		}
		if !validOrigin(url) || !tokenFormat.MatchString(token) || token == identityToken || token == chatToken {
			return nil, errors.New("invalid Session RPC configuration")
		}
		dest = endpoint{"session", strings.TrimSuffix(url, "/"), "/internal/resolve", token}
	default:
		return nil, errors.New("invalid SIMPLECHAT_SESSION_OWNER")
	}
	return &Resolver{
		session: dest,
		chat:    endpoint{"chat", strings.TrimSuffix(chatURL, "/"), "/internal/files/resolve", chatToken},
		client: &http.Client{
			Transport: &http.Transport{
				DialContext:         (&net.Dialer{Timeout: time.Second}).DialContext,
				TLSHandshakeTimeout: time.Second,
				MaxIdleConnsPerHost: 16,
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
			var public delivery.Error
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
	propagation.TraceContext{}.Inject(ctx, propagation.HeaderCarrier(req.Header))
	resp, err := r.client.Do(req)
	if err != nil {
		span.SetStatus(codes.Error, "")
		return 0, nil, err
	}
	defer resp.Body.Close()
	span.SetAttributes(attribute.Int("http.response.status_code", resp.StatusCode))
	// The RPCs return only session or file metadata, never file bytes.
	const maxMetadata = 64 << 10
	body, err := io.ReadAll(io.LimitReader(resp.Body, maxMetadata+1))
	if resp.StatusCode >= 500 || len(body) > maxMetadata || err != nil {
		span.SetStatus(codes.Error, "")
	}
	if len(body) > maxMetadata {
		body = nil
	}
	return resp.StatusCode, body, err
}

func unavailable(code string) error {
	return &delivery.Error{Code: code, Status: http.StatusServiceUnavailable}
}

func (r *Resolver) ResolveSession(ctx context.Context, input delivery.SessionRequest) (string, error) {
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

func (r *Resolver) ResolveFile(ctx context.Context, input delivery.FileRequest) (delivery.File, error) {
	body, err := r.post(ctx, r.chat, input, true)
	if err != nil {
		return delivery.File{}, err
	}
	// A missing preview field must not silently authorize the full object.
	var item struct {
		delivery.File
		Preview *bool `json:"preview"`
	}
	if json.Unmarshal(body, &item) != nil || item.Preview == nil || *item.Preview != input.Preview ||
		item.Size <= 0 || item.Name == "" || item.MIME == "" || strings.ContainsAny(item.MIME, "\r\n") ||
		!validKey(item.Key, input.Preview) {
		return delivery.File{}, unavailable("chat_unavailable")
	}
	switch item.Kind {
	case "avatar", "photo", "video", "file", "voice":
		item.File.Preview = input.Preview
		return item.File, nil
	default:
		return delivery.File{}, unavailable("chat_unavailable")
	}
}

func validKey(key string, preview bool) bool {
	parts := strings.SplitN(key, "/", 3)
	if len(parts) != 3 || parts[0] != "objects" || !canonicalID(parts[1]) {
		return false
	}
	return (preview && parts[2] == "preview") || (!preview && parts[2] == "content")
}

// Transcription only accepts a worker lease. Chat reauthorizes the voice
// message on every call, and only the delivery process receives an S3 key.
func (r *Resolver) Transcription(workerToken, resolveToken string) (delivery.ResolveVoice, error) {
	for _, token := range []string{workerToken, resolveToken} {
		if !tokenFormat.MatchString(token) || workerToken == resolveToken ||
			token == r.chat.token || token == r.session.token ||
			token == os.Getenv("SIMPLECHAT_FILES_IDENTITY_RPC_KEY") ||
			token == os.Getenv("SIMPLECHAT_SESSION_RPC_KEY") ||
			token == os.Getenv("SIMPLECHAT_INTERNAL_TOKEN") {
			return nil, errors.New("invalid transcription RPC credentials")
		}
	}
	dest := endpoint{"chat", r.chat.origin, "/internal/transcription/resolve", resolveToken}
	return func(ctx context.Context, job delivery.VoiceLease) (delivery.File, error) {
		body, err := r.post(ctx, dest, job, true)
		if err != nil {
			return delivery.File{}, err
		}
		var item struct {
			Key  string `json:"key"`
			Size int64  `json:"size"`
		}
		d := json.NewDecoder(bytes.NewReader(body))
		d.DisallowUnknownFields()
		if d.Decode(&item) != nil || !validKey(item.Key, false) || item.Size <= 0 || item.Size >= 4<<20 {
			return delivery.File{}, unavailable("chat_unavailable")
		}
		return delivery.File{Key: item.Key, Size: item.Size, Kind: "voice", MIME: "audio/mp4"}, nil
	}, nil
}

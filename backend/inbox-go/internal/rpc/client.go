// Package rpc resolves the current account and obtains its private chat snapshot.
package rpc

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

	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/trace"

	"simplechat/chat-read/probe"
)

type endpoint struct {
	service, origin, token string
}

type Client struct {
	http                                 *http.Client
	webOrigin                            string
	resolver, chat                       endpoint
	combined, diagnostics, probeFailures bool
	onRetry                              func(string)
	onFailure                            func(context.Context, string)
	traces                               *probe.Store
}

var (
	tokenFormat = regexp.MustCompile(`^[!-~]{32,}$`)
	codeFormat  = regexp.MustCompile(`^[a-z][a-z0-9_]{0,127}$`)
)

func setting(name, fallback string) string {
	if v, ok := os.LookupEnv("SIMPLECHAT_" + name); ok {
		return v
	}
	return fallback
}

func validOrigin(raw string) bool {
	u, err := url.Parse(raw)
	return err == nil && (u.Scheme == "http" || u.Scheme == "https") &&
		u.Hostname() != "" && u.User == nil && raw == u.Scheme+"://"+u.Host
}

func destination(service, token string) endpoint {
	name := strings.ToUpper(strings.ReplaceAll(service, "-", "_"))
	return endpoint{service, setting(name+"_URL", "http://"+service+":8000"), token}
}

// Keep the combined session credential separate from the legacy Identity
// callers even when a deployment injects all keys into a single environment.
func legacyResolverKey(token string) bool {
	for _, name := range []string{
		"INBOX_IDENTITY_RPC_KEY", "CALLS_IDENTITY_RPC_KEY", "PROFILE_RPC_KEY",
		"PRESENCE_IDENTITY_RPC_KEY", "FILES_IDENTITY_RPC_KEY",
		"CHAT_READ_IDENTITY_RPC_KEY", "CHAT_WRITE_IDENTITY_RPC_KEY",
	} {
		if token == setting(name, "") {
			return true
		}
	}
	return false
}

func New() (*Client, error) {
	origin := setting("WEB_ORIGIN", "https://localhost")
	if !validOrigin(origin) || !strings.HasPrefix(origin, "https://") {
		return nil, errors.New("invalid web origin")
	}
	owner := setting("SESSION_OWNER", "identity")
	mode := setting("INBOX_SESSION_MODE", "split")
	if (owner != "identity" && owner != "session") || (mode != "split" && mode != "combined") ||
		(owner == "session" && mode != "combined") {
		return nil, errors.New("invalid Inbox session routing")
	}
	snapshot := setting("INBOX_SNAPSHOT_OWNER", "chat")
	if snapshot != "chat" && snapshot != "chat-read" {
		return nil, errors.New("invalid Inbox snapshot owner")
	}

	identityKey := setting("INBOX_IDENTITY_RPC_KEY", "")
	key := identityKey
	if mode == "combined" {
		key = setting("SESSION_RPC_KEY", "")
		if legacyResolverKey(key) {
			return nil, errors.New("combined resolution requires a dedicated credential")
		}
	}
	resolver := destination(owner, key)
	chat := destination(snapshot, setting("INBOX_RPC_KEY", ""))
	legacy := setting("INTERNAL_TOKEN", "")
	if !validOrigin(resolver.origin) || !validOrigin(chat.origin) ||
		!tokenFormat.MatchString(key) || !tokenFormat.MatchString(chat.token) ||
		key == legacy || chat.token == legacy || key == chat.token || chat.token == identityKey {
		return nil, errors.New("invalid Inbox RPC configuration")
	}

	return &Client{
		webOrigin:     origin,
		resolver:      resolver,
		chat:          chat,
		combined:      mode == "combined",
		diagnostics:   setting("INBOX_DIAGNOSTICS", "") == "1",
		probeFailures: setting("LOAD_LIST_PROBE", "") == "1",
		http: &http.Client{
			Transport: &http.Transport{
				DialContext:         (&net.Dialer{Timeout: time.Second}).DialContext,
				TLSHandshakeTimeout: time.Second,
				MaxIdleConnsPerHost: 20,
				MaxConnsPerHost:     100,
				IdleConnTimeout:     5 * time.Second,
			},
			// Do not send a scoped token or access token to a redirect target.
			CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
		},
	}, nil
}

// SetMonitor installs optional counters before the first request.
func (c *Client) SetMonitor(retry func(string), failure func(context.Context, string)) {
	c.onRetry, c.onFailure = retry, failure
}

// SetTraces links retries to the request timed by the opt-in load probe.
func (c *Client) SetTraces(store *probe.Store) { c.traces = store }

func (c *Client) Close() { c.http.CloseIdleConnections() }

type Error struct {
	Status   int
	Code     string
	attempts string
}

func (e *Error) Error() string { return e.Code }

func (e *Error) Write(w http.ResponseWriter) {
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.Header().Set("Content-Type", "application/json")
	if e.Status >= 500 && e.attempts != "" {
		w.Header().Set("X-Load-List-Failure", e.attempts)
	}
	body, _ := json.Marshal(map[string]string{"code": e.Code})
	w.WriteHeader(e.Status)
	_, _ = w.Write(body)
}

func Unavailable(ctx context.Context) *Error {
	return &Error{Status: 503, Code: "service_unavailable", attempts: failureHeader(ctx)}
}

const (
	maxMetadata = 64 << 10
	maxSnapshot = 64 << 20
)

func (c *Client) Snapshot(ctx context.Context, body []byte, v2 bool) ([]byte, *Error) {
	path := "/internal/inbox/snapshot"
	if v2 {
		path += "-v2"
	}
	return c.post(ctx, c.chat, path, body, true, maxSnapshot)
}

// Retried reads share the original deadline. A session request that records
// user activity must never be repeated after an ambiguous failure.
func (c *Client) post(ctx context.Context, dest endpoint, path string, body []byte, retryable bool, limit int64) ([]byte, *Error) {
	ctx, cancel := context.WithTimeout(ctx, 4*time.Second)
	defer cancel()
	for attempt := 0; attempt < 2; attempt++ {
		status, data, err := c.attempt(ctx, dest, path, body, limit)
		if retryable && attempt == 0 && ctx.Err() == nil && (err != nil || status == 502 || status == 503 || status == 504) {
			if id := probe.TraceID(ctx); id != "" && dest == c.chat {
				c.traces.Add(id, map[string]int64{"list_retry": 1})
			}
			if c.onRetry != nil {
				c.onRetry(dest.service)
			}
			select {
			case <-time.After(50*time.Millisecond + rand.N(50*time.Millisecond)):
				continue
			case <-ctx.Done():
			}
		}
		if err != nil || ctx.Err() != nil {
			break
		}
		switch status {
		case 200:
			if json.Valid(data) {
				return data, nil
			}
		case 400, 401, 403, 404, 409, 422:
			var response struct {
				Code string `json:"code"`
			}
			if json.Unmarshal(data, &response) == nil && codeFormat.MatchString(response.Code) {
				return nil, &Error{Status: status, Code: response.Code}
			}
		}
		break
	}
	if c.onFailure != nil {
		c.onFailure(ctx, "http."+dest.service)
	}
	return nil, Unavailable(ctx)
}

func (c *Client) attempt(ctx context.Context, dest endpoint, path string, body []byte, limit int64) (status int, data []byte, err error) {
	ctx, span := otel.Tracer("simplechat").Start(ctx, "POST "+path, trace.WithSpanKind(trace.SpanKindClient),
		trace.WithAttributes(attribute.String("server.address", dest.service), attribute.String("http.request.method", "POST")))
	defer span.End()
	if c.probeFailures {
		var finish func(int, error)
		ctx, finish = measureAttempt(ctx, path)
		defer func() { finish(status, err) }()
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, dest.origin+path, bytes.NewReader(body))
	if err != nil {
		return 0, nil, err
	}
	req.GetBody = nil
	req.Header.Set("X-Internal-Token", dest.token)
	req.Header.Set("Content-Type", "application/json")
	if id := probe.TraceID(ctx); c.diagnostics && id != "" {
		req.Header.Set("X-Load-Trace", id)
	}
	propagation.TraceContext{}.Inject(ctx, propagation.HeaderCarrier(req.Header))
	resp, err := c.http.Do(req)
	if err != nil {
		span.SetStatus(codes.Error, "")
		return 0, nil, err
	}
	defer resp.Body.Close()
	span.SetAttributes(attribute.Int("http.response.status_code", resp.StatusCode))
	data, err = io.ReadAll(io.LimitReader(resp.Body, limit+1))
	if resp.StatusCode >= 500 || err != nil || int64(len(data)) > limit {
		span.SetStatus(codes.Error, "")
	}
	if int64(len(data)) > limit {
		data = nil
	}
	return resp.StatusCode, data, err
}

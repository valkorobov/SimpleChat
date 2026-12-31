package core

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

	"simplechat/chat-read/shared"
)

type Actor struct {
	Account, Session uuid.UUID
	Generation       int64
	Client           string
}
type Client struct {
	http                                         *http.Client
	monitor                                      *shared.Monitor
	webOrigin, resolver                          string
	internalKey, sessionKey, webCallKey, voipKey string
	origins                                      map[string]string
}

var tokenFormat = regexp.MustCompile(`^[!-~]{32,}$`)
var codeFormat = regexp.MustCompile(`^[a-z][a-z0-9_]{0,127}$`)

func validOrigin(raw string) bool {
	u, err := url.Parse(raw)
	return err == nil && (u.Scheme == "http" || u.Scheme == "https") && u.Hostname() != "" && u.User == nil && raw == u.Scheme+"://"+u.Host
}

func NewClient() (*Client, error) {
	c := &Client{
		webOrigin: setting("WEB_ORIGIN"), resolver: setting("SESSION_OWNER"),
		internalKey: setting("INTERNAL_TOKEN"), sessionKey: setting("SESSION_RPC_KEY"),
		webCallKey: setting("WEB_CALL_RPC_KEY"), voipKey: setting("VOIP_RPC_KEY"),
		origins: make(map[string]string),
	}
	if c.resolver == "" {
		c.resolver = "identity"
	}
	if c.webOrigin == "" {
		c.webOrigin = "https://localhost"
	}
	if !validOrigin(c.webOrigin) || !strings.HasPrefix(c.webOrigin, "https://") || c.resolver != "identity" && c.resolver != "session" {
		return nil, errors.New("invalid Notifications resolver")
	}
	for _, name := range []string{"identity", "chat", "calls", "session"} {
		src, ok := os.LookupEnv("SIMPLECHAT_" + strings.ToUpper(name) + "_URL")
		if !ok {
			src = "http://" + name + ":8000"
		}
		if !validOrigin(src) {
			return nil, errors.New("invalid Notifications RPC destination")
		}
		c.origins[name] = src
	}
	credentials := []string{c.internalKey, c.voipKey, c.webCallKey}
	if c.resolver == "session" {
		credentials = append(credentials, c.sessionKey)
	}
	seen := make(map[string]bool)
	for _, key := range credentials {
		if !tokenFormat.MatchString(key) || seen[key] {
			return nil, errors.New("invalid or reused Notifications RPC credential")
		}
		seen[key] = true
	}
	c.http = &http.Client{
		Transport:     &http.Transport{DialContext: (&net.Dialer{Timeout: time.Second}).DialContext, TLSHandshakeTimeout: time.Second, MaxIdleConnsPerHost: 20, MaxConnsPerHost: 100, IdleConnTimeout: 5 * time.Second},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	return c, nil
}

func (c *Client) Close() { c.http.CloseIdleConnections() }

func (s *Service) Auth(r *http.Request) (Actor, *Error) {
	input, err := shared.ParseSession(r, s.RPC.webOrigin)
	if err != nil {
		var e *shared.Error
		if errors.As(err, &e) {
			return Actor{}, Fail(e.Status, e.Code)
		}
		return Actor{}, Unavailable()
	}
	// Registrations are passive even with X-User-Activity set by an old client.
	input.Activity = false
	var session struct {
		Account    uuid.UUID       `json:"account_id"`
		ID         uuid.UUID       `json:"session_id"`
		Client     string          `json:"client"`
		Generation *int64          `json:"generation"`
		Activity   *time.Time      `json:"last_user_activity_at"`
		Expires    *time.Time      `json:"access_expires_at"`
		Created    *time.Time      `json:"created_at"`
		Revoked    json.RawMessage `json:"revoked_at"`
	}
	if err := s.RPC.Post(r.Context(), "/internal/resolve", input, &session); err != nil {
		return Actor{}, Public(err)
	}
	if session.ID.String() != input.ExpectedID || session.Client != input.Client || session.Account == uuid.Nil ||
		session.Generation == nil || session.Activity == nil || session.Expires == nil || session.Created == nil || string(session.Revoked) != "null" {
		return Actor{}, Unavailable()
	}
	return Actor{session.Account, session.ID, *session.Generation, session.Client}, nil
}

func (s *Service) Allowed(ctx context.Context, account, sid uuid.UUID, client string, generation *int64) (bool, error) {
	var allowed *bool
	err := s.RPC.Post(ctx, "/internal/push/session", map[string]any{"account_id": account, "session_id": sid, "generation": generation, "client": client}, &allowed)
	if err != nil {
		return false, err
	}
	if allowed == nil {
		return false, Unavailable()
	}
	return *allowed, nil
}

// Bind each private operation to its owner, credential and retry policy.
// Switching the passive resolver never moves the live push checks to Session.
func (c *Client) Post(ctx context.Context, path string, body, dest any) error {
	var service string
	token := c.internalKey
	retry := true
	switch path {
	case "/internal/resolve":
		service = c.resolver
		if service == "session" {
			token = c.sessionKey
		}
	case "/internal/push/session", "/internal/push/inactive", "/internal/push/security":
		service = "identity"
	case "/internal/push/message", "/internal/push/membership":
		service = "chat"
	case "/internal/calls/activity-verify", "/internal/calls/group-verify", "/internal/calls/web-push-claim":
		service, token, retry = "calls", c.webCallKey, false
	default:
		return Unavailable()
	}
	data, err := json.Marshal(body)
	if err != nil {
		return Unavailable()
	}
	ctx, cancel := context.WithTimeout(ctx, 4*time.Second)
	defer cancel()
	for attempt := 0; attempt < 2; attempt++ {
		status, raw, err := c.attempt(ctx, service, path, token, data)
		if attempt == 0 && retry && ctx.Err() == nil && (err != nil || status == 502 || status == 503 || status == 504) {
			c.monitor.Retry(service)
			select {
			case <-ctx.Done():
			case <-time.After(50*time.Millisecond + rand.N(50*time.Millisecond)):
				continue
			}
		}
		if err != nil || ctx.Err() != nil {
			break
		}
		switch status {
		case 200:
			if json.Unmarshal(raw, dest) == nil {
				return nil
			}
		case 400, 401, 403, 404, 409, 422:
			var failure struct {
				Code string `json:"code"`
			}
			if json.Unmarshal(raw, &failure) == nil && codeFormat.MatchString(failure.Code) {
				return Fail(status, failure.Code)
			}
		}
		break
	}
	c.monitor.Failure(ctx, "http."+service)
	return Unavailable()
}

func (c *Client) attempt(ctx context.Context, service, path, token string, body []byte) (int, []byte, error) {
	ctx, span := otel.Tracer("simplechat").Start(ctx, "POST "+path, trace.WithSpanKind(trace.SpanKindClient), trace.WithAttributes(attribute.String("server.address", service), attribute.String("http.request.method", "POST")))
	defer span.End()
	r, err := http.NewRequestWithContext(ctx, "POST", c.origins[service]+path, bytes.NewReader(body))
	if err != nil {
		return 0, nil, err
	}
	r.GetBody = nil
	r.Header.Set("X-Internal-Token", token)
	r.Header.Set("Content-Type", "application/json")
	propagation.TraceContext{}.Inject(ctx, propagation.HeaderCarrier(r.Header))
	resp, err := c.http.Do(r)
	if err != nil {
		span.SetStatus(codes.Error, "")
		return 0, nil, err
	}
	defer resp.Body.Close()
	span.SetAttributes(attribute.Int("http.response.status_code", resp.StatusCode))
	const limit = 128 << 10
	raw, err := io.ReadAll(io.LimitReader(resp.Body, limit+1))
	if len(raw) > limit {
		err = Unavailable()
	}
	if err != nil || resp.StatusCode >= 500 {
		span.SetStatus(codes.Error, "")
	}
	return resp.StatusCode, raw, err
}

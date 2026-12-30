package upstream

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"
	"time"

	"go.opentelemetry.io/otel/trace"

	"simplechat/file-delivery/internal/delivery"
)

const (
	identityToken = "test-identity-token-0000000000000000"
	chatToken     = "test-chat-token-00000000000000000000"
	sessionID     = "92f89af7-10fc-4ccb-8076-6031405a52be"
	actorID       = "20b9085a-3323-4ee3-b42f-51562500ee62"
	objectKey     = "objects/40420862-ab10-4665-89d1-92ed68e05569/content"
	sessionJSON   = `{"session_id":"` + sessionID + `","account_id":"` + actorID + `","client":"web",
		"generation":0,"created_at":"2026-12-28T10:00:00Z","last_user_activity_at":"2026-12-28T10:00:00Z",
		"access_expires_at":"2026-12-28T10:30:00Z","revoked_at":null}`
	fileJSON = `{"key":"` + objectKey + `","name":"video.mp4","mime":"video/mp4","size":10,"kind":"video","preview":false}`
)

func testResolver(t *testing.T, origin string) *Resolver {
	t.Helper()
	r, err := NewResolver(origin, origin, identityToken, chatToken, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(r.Close)
	return r
}

func requireError(t *testing.T, err error, status int, code string) {
	t.Helper()
	var public *delivery.Error
	if !errors.As(err, &public) || public.Status != status || public.Code != code {
		t.Fatalf("want %d %q, got %v", status, code, err)
	}
}

func TestScopedRequests(t *testing.T) {
	const messageID = "13d6da37-18db-492b-9673-ed846e10126f"
	ctx := trace.ContextWithSpanContext(t.Context(), trace.NewSpanContext(trace.SpanContextConfig{
		TraceID: trace.TraceID{1}, SpanID: trace.SpanID{2},
	}))
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		if req.Method != "POST" || req.Header.Get("Content-Type") != "application/json" || req.Header.Get("Traceparent") == "" {
			t.Error("missing RPC method, JSON or trace context")
		}
		var got, want map[string]any
		if err := json.NewDecoder(req.Body).Decode(&got); err != nil {
			t.Error(err)
		}
		var token string
		switch req.URL.Path {
		case "/internal/resolve":
			token = identityToken
			want = map[string]any{"access_token": "test-access", "client": "web", "expected_id": sessionID, "ip": "127.0.0.1", "activity": false}
			io.WriteString(w, sessionJSON)
		case "/internal/files/resolve":
			token = chatToken
			want = map[string]any{"actor": actorID, "target": "message", "identifier": messageID, "preview": false}
			io.WriteString(w, fileJSON)
		default:
			t.Error("unexpected private endpoint")
		}
		if !reflect.DeepEqual(got, want) || !reflect.DeepEqual(req.Header.Values("X-Internal-Token"), []string{token}) {
			t.Error("invalid request body or scoped credentials")
		}
	}))
	defer server.Close()
	r := testResolver(t, server.URL+"/")
	ip := "127.0.0.1"
	account, err := r.ResolveSession(ctx, delivery.SessionRequest{Client: "web", ExpectedID: sessionID, AccessToken: "test-access", IP: &ip})
	if err != nil || account != actorID {
		t.Fatalf("resolve session: %v", err)
	}
	file, err := r.ResolveFile(ctx, delivery.FileRequest{Actor: account, Target: "message", Identifier: messageID})
	if err != nil || file.Key != objectKey || file.MIME != "video/mp4" || file.Size != 10 || file.Preview {
		t.Fatalf("resolve file: %v", err)
	}
}

type roundTrip func(*http.Request) (*http.Response, error)

func (fn roundTrip) RoundTrip(req *http.Request) (*http.Response, error) { return fn(req) }

func response(status int, body string) *http.Response {
	return &http.Response{StatusCode: status, Body: io.NopCloser(strings.NewReader(body)), Header: make(http.Header)}
}

func TestRPCRetries(t *testing.T) {
	for _, tc := range []struct {
		service   string
		active    bool
		status    int // zero indicates a transport failure
		wantCount int
	}{
		{"identity", true, 503, 1}, {"identity", true, 0, 1},
		{"identity", false, 500, 1}, {"identity", false, 0, 2},
		{"identity", false, 502, 2}, {"chat", false, 503, 2}, {"chat", false, 504, 2},
	} {
		r := testResolver(t, "http://internal")
		var calls, retries, failures int
		var deadline time.Time
		r.client.Transport = roundTrip(func(req *http.Request) (*http.Response, error) {
			calls++
			got, ok := req.Context().Deadline()
			if !ok || time.Until(got) > 4*time.Second || calls > 1 && got != deadline {
				t.Error("RPC did not share the four-second deadline")
			}
			deadline = got
			if tc.status == 0 {
				return nil, errors.New("connection dropped")
			}
			return response(tc.status, "{}"), nil
		})
		r.onRetry = func(dependency string) {
			if dependency == tc.service {
				retries++
			}
		}
		r.onFailure = func(ctx context.Context, operation string) {
			if got, ok := ctx.Deadline(); !ok || got != deadline {
				t.Error("missing RPC context in failure handler")
			}
			if operation == "http."+tc.service {
				failures++
			}
		}
		var err error
		if tc.service == "identity" {
			_, err = r.ResolveSession(t.Context(), delivery.SessionRequest{Activity: tc.active})
		} else {
			_, err = r.ResolveFile(t.Context(), delivery.FileRequest{})
		}
		requireError(t, err, 503, "service_unavailable")
		if calls != tc.wantCount || retries != calls-1 || failures != 1 {
			t.Fatalf("%+v: calls %d, retries %d, failures %d", tc, calls, retries, failures)
		}
	}
}

func TestRetryRecoveryAndCancellation(t *testing.T) {
	for _, abort := range []bool{false, true} {
		r := testResolver(t, "http://chat")
		ctx, cancel := context.WithCancel(t.Context())
		calls := 0
		r.client.Transport = roundTrip(func(req *http.Request) (*http.Response, error) {
			calls++
			if calls == 1 {
				return response(503, ""), nil
			}
			return response(200, fileJSON), nil
		})
		if abort {
			r.onRetry = func(string) { cancel() }
		}
		item, err := r.ResolveFile(ctx, delivery.FileRequest{})
		cancel()
		if abort {
			requireError(t, err, 503, "service_unavailable")
			if calls != 1 {
				t.Error("called Chat again after cancellation")
			}
		} else if err != nil || calls != 2 || item.Key != objectKey {
			t.Errorf("retry failed: calls %d, error %v", calls, err)
		}
	}
}

func TestMalformedAndRejectedResponses(t *testing.T) {
	r := testResolver(t, "http://internal")
	session := delivery.SessionRequest{Client: "web", ExpectedID: sessionID}
	for _, body := range []string{
		"{}", strings.Replace(sessionJSON, sessionID, actorID, 1), strings.Replace(sessionJSON, "web", "ios", 1),
		strings.Replace(sessionJSON, "null", `"2026-12-28T10:01:00Z"`, 1),
		strings.Replace(sessionJSON, `"generation":0,`, "", 1), strings.Replace(sessionJSON, actorID, "invalid", 1),
	} {
		r.client.Transport = roundTrip(func(*http.Request) (*http.Response, error) { return response(200, body), nil })
		_, err := r.ResolveSession(t.Context(), session)
		requireError(t, err, 503, "service_unavailable")
	}
	for _, body := range []string{
		"{}", strings.Replace(fileJSON, `,"preview":false`, "", 1), strings.Replace(fileJSON, "false", "true", 1),
		strings.Replace(fileJSON, "content", "source", 1), strings.Replace(fileJSON, "content", "preview", 1),
		strings.Replace(fileJSON, "video/mp4", `video/mp4\r\nX-Bad: 1`, 1),
		strings.Replace(fileJSON, `"kind":"video"`, `"kind":"unknown"`, 1),
	} {
		r.client.Transport = roundTrip(func(*http.Request) (*http.Response, error) { return response(200, body), nil })
		_, err := r.ResolveFile(t.Context(), delivery.FileRequest{})
		requireError(t, err, 503, "chat_unavailable")
	}
	for _, status := range []int{400, 401, 403, 404, 409, 422} {
		r.client.Transport = roundTrip(func(*http.Request) (*http.Response, error) { return response(status, `{"code":"not_found"}`), nil })
		_, err := r.ResolveFile(t.Context(), delivery.FileRequest{})
		requireError(t, err, status, "not_found")
	}
	for _, resp := range []*http.Response{
		response(403, `{"code":"private details"}`), response(422, "{}"), response(200, "not JSON"),
		response(200, fileJSON+strings.Repeat(" ", 64<<10)),
	} {
		r.client.Transport = roundTrip(func(*http.Request) (*http.Response, error) { return resp, nil })
		_, err := r.ResolveFile(t.Context(), delivery.FileRequest{})
		requireError(t, err, 503, "service_unavailable")
	}
}

func TestPreviewMustUsePreviewKey(t *testing.T) {
	r := testResolver(t, "http://chat")
	metadata := strings.Replace(fileJSON, "false", "true", 1)
	r.client.Transport = roundTrip(func(*http.Request) (*http.Response, error) { return response(200, metadata), nil })
	request := delivery.FileRequest{Target: "message", Preview: true}
	_, err := r.ResolveFile(t.Context(), request)
	requireError(t, err, 503, "chat_unavailable")
	metadata = strings.Replace(metadata, "/content", "/preview", 1)
	preview, err := r.ResolveFile(t.Context(), request)
	if err != nil || !preview.Preview || !strings.HasSuffix(preview.Key, "/preview") {
		t.Errorf("preview unavailable: %v", err)
	}
}

func TestNoCredentialRedirect(t *testing.T) {
	origin := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		if req.URL.Path == "/unexpected" {
			t.Error("followed a private redirect")
		}
		w.Header().Set("Location", "/unexpected")
		w.WriteHeader(307)
	}))
	defer origin.Close()
	resolver := testResolver(t, origin.URL)
	_, err := resolver.ResolveSession(t.Context(), delivery.SessionRequest{})
	requireError(t, err, 503, "service_unavailable")
	s := testStore(t, origin.URL)
	_, err = s.Open(t.Context(), objectKey, nil)
	requireError(t, err, 503, "storage_unavailable")
}

func TestInvalidConfig(t *testing.T) {
	for _, raw := range []string{"", "http://", "ftp://files", "http://localhost/bad", "http://u:p@files", "http://localhost?auth=hidden"} {
		if _, err := NewResolver(raw, "http://chat", identityToken, chatToken, nil, nil); err == nil {
			t.Error("bad identity URL accepted")
		}
		if _, err := NewStore(raw, "bucket", "user", "secret"); err == nil {
			t.Error("bad storage URL accepted")
		}
	}
	for _, bad := range []string{"short", identityToken + "\n", identityToken + "Я"} {
		if _, err := NewResolver("http://identity", "http://chat", identityToken, bad, nil, nil); err == nil {
			t.Error("bad key accepted")
		}
	}
}

func TestSessionServiceSelection(t *testing.T) {
	token := strings.Repeat("s", 64)
	api := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/internal/resolve" || r.Header.Get("X-Internal-Token") != token {
			t.Error("wrong Session route or key")
		}
		io.WriteString(w, sessionJSON)
	}))
	defer api.Close()
	t.Setenv("SIMPLECHAT_SESSION_OWNER", "session")
	t.Setenv("SIMPLECHAT_SESSION_URL", api.URL)
	t.Setenv("SIMPLECHAT_SESSION_RPC_KEY", token)
	r := testResolver(t, "http://127.0.0.1:1")
	account, err := r.ResolveSession(t.Context(), delivery.SessionRequest{Client: "web", ExpectedID: sessionID})
	if err != nil || account != actorID || r.chat.origin == api.URL {
		t.Fatal("wrong upstream", err)
	}
	for _, tc := range [][3]string{{"session", api.URL, chatToken}, {"session", api.URL, ""}, {"session", api.URL + "/invalid", token}, {"unknown", api.URL, token}} {
		t.Setenv("SIMPLECHAT_SESSION_OWNER", tc[0])
		t.Setenv("SIMPLECHAT_SESSION_URL", tc[1])
		t.Setenv("SIMPLECHAT_SESSION_RPC_KEY", tc[2])
		if _, err := NewResolver(api.URL, api.URL, identityToken, chatToken, nil, nil); err == nil {
			t.Error("accepted invalid Session configuration")
		}
	}
}

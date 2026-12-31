package rpc

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"regexp"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/google/uuid"
	"go.opentelemetry.io/otel/trace"

	"simplechat/chat-read/probe"
)

const (
	origin      = "https://chat.example.test"
	sessionID   = "00000000-0000-4000-8000-000000000001"
	accountID   = "00000000-0000-4000-8000-000000000002"
	traceID     = "aabbccddeeffaabbccddeeffaabbccdd"
	identityKey = "identity-only-credential-for-tests"
	sessionKey  = "combined-only-credential-for-tests"
	chatKey     = "snapshot-only-credential-for-tests"
	verified    = `{"client":"ios","account_id":"` + accountID + `","session_id":"` + sessionID + `","generation":1,"revoked_at":null,"created_at":"2026-01-01T00:00:00Z","access_expires_at":"2027-01-01T00:00:00Z","last_user_activity_at":"2026-01-02T00:00:00Z"}`
	preview     = `{"id":7,"kind":"session.created","created_at":"2026-01-02T00:00:00Z","count":3,"unread_count":1}`
)

func config(t *testing.T) {
	t.Helper()
	for key, value := range map[string]string{
		"WEB_ORIGIN": origin, "SESSION_OWNER": "identity", "INBOX_SESSION_MODE": "split",
		"INBOX_SNAPSHOT_OWNER": "chat", "INBOX_IDENTITY_RPC_KEY": identityKey, "SESSION_RPC_KEY": sessionKey,
		"INBOX_RPC_KEY": chatKey, "INTERNAL_TOKEN": "", "INBOX_DIAGNOSTICS": "", "LOAD_LIST_PROBE": "",
		"IDENTITY_URL": "http://identity:8000", "SESSION_URL": "http://session:8000",
		"CHAT_URL": "http://chat:8000", "CHAT_READ_URL": "http://chat-read:8000",
	} {
		t.Setenv("SIMPLECHAT_"+key, value)
	}
}

func client(t *testing.T) *Client {
	t.Helper()
	c, err := New()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(c.Close)
	return c
}

func request(kind string) *http.Request {
	r := httptest.NewRequest(http.MethodGet, "/v1/chats", nil)
	r.RemoteAddr = "192.0.2.1:2345"
	r.Header.Set("X-SimpleChat-Client", kind)
	r.Header.Set("X-Session-ID", sessionID)
	r.Header.Set("X-Forwarded-For", "192.0.2.2")
	r.Header.Set("X-Load-Trace", traceID)
	if kind == "ios" {
		r.Header.Set("Authorization", "Bearer user-access")
	} else {
		r.Header.Set("Origin", origin)
		r.Header.Set("Cookie", "__Host-sc-access=user-access")
	}
	return r
}

func TestRouting(t *testing.T) {
	for _, tc := range []struct {
		owner, mode, kind, snapshot string
		v2                          bool
	}{
		{"identity", "split", "ios", "chat", false},
		{"identity", "combined", "web", "chat-read", true},
		{"session", "combined", "ios", "chat-read", false},
	} {
		t.Run(tc.owner+"-"+tc.mode, func(t *testing.T) {
			config(t)
			t.Setenv("SIMPLECHAT_INBOX_SESSION_MODE", tc.mode)
			t.Setenv("SIMPLECHAT_SESSION_OWNER", tc.owner)
			t.Setenv("SIMPLECHAT_INBOX_SNAPSHOT_OWNER", tc.snapshot)
			t.Setenv("SIMPLECHAT_INBOX_DIAGNOSTICS", "1")
			checkHeaders := func(r *http.Request, token string) {
				if r.Method != "POST" || r.Header.Get("Content-Type") != "application/json" || r.Header.Get("X-Internal-Token") != token ||
					r.Header.Get("Authorization") != "" || r.Header.Get("Cookie") != "" || r.Header.Get("Origin") != "" ||
					r.Header.Get("X-Load-Trace") != traceID || !strings.HasPrefix(r.Header.Get("Traceparent"), "00-"+traceID+"-") {
					t.Error("incorrect RPC headers")
				}
			}
			var auth, security, snap atomic.Int32
			resolver := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var payload map[string]any
				if json.NewDecoder(r.Body).Decode(&payload) != nil {
					t.Error("invalid JSON")
					return
				}
				if r.URL.Path == "/internal/security-preview" {
					checkHeaders(r, identityKey)
					if len(payload) != 1 || payload["account_id"] != accountID || auth.Load() != 1 {
						t.Error("unverified account")
					}
					security.Add(1)
					io.WriteString(w, preview)
					return
				}
				auth.Add(1)
				if len(payload) != 5 || payload["expected_id"] != sessionID ||
					payload["access_token"] != "user-access" || payload["client"] != tc.kind ||
					payload["ip"] != "192.0.2.1" || payload["activity"] != true {
					t.Error("incorrect session request")
				}
				body := strings.Replace(verified, "ios", tc.kind, 1)
				if tc.mode == "split" {
					checkHeaders(r, identityKey)
					if r.URL.Path != "/internal/resolve" {
						t.Error(r.URL.Path)
					}
					io.WriteString(w, body)
				} else {
					checkHeaders(r, sessionKey)
					if r.URL.Path != "/internal/resolve-inbox" {
						t.Error(r.URL.Path)
					}
					fmt.Fprintf(w, `{"session":%s,"preview":%s}`, body, preview)
				}
			}))
			defer resolver.Close()
			chat := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				checkHeaders(r, chatKey)
				path := "/internal/inbox/snapshot"
				if tc.v2 {
					path += "-v2"
				}
				body, err := io.ReadAll(r.Body)
				if err != nil || r.URL.Path != path || string(body) != `{"known":[]}` {
					t.Error("incorrect snapshot request")
				}
				snap.Add(1)
				io.WriteString(w, `{"rows":[]}`)
			}))
			defer chat.Close()
			t.Setenv("SIMPLECHAT_"+strings.ToUpper(tc.owner)+"_URL", resolver.URL)
			t.Setenv("SIMPLECHAT_"+strings.ReplaceAll(strings.ToUpper(tc.snapshot), "-", "_")+"_URL", chat.URL)
			c := client(t)
			r := request(tc.kind)
			r.URL.RawQuery = "account_id=" + sessionID + "&include_saved=0&include_saved=YeS"
			r.Header.Set("X-User-Activity", "1")
			id, _ := trace.TraceIDFromHex(traceID)
			ctx := trace.ContextWithSpanContext(r.Context(), trace.NewSpanContext(trace.SpanContextConfig{TraceID: id, SpanID: trace.SpanID{1}}))
			r = c.WithContext(r.WithContext(ctx))
			actor, system, failure := c.Resolve(r)
			if failure != nil || actor.String() != accountID || string(system) != preview || !IncludeSaved(r) {
				t.Fatalf("resolve failed: %v", failure)
			}
			data, failure := c.Snapshot(r.Context(), []byte(`{"known":[]}`), tc.v2)
			var expectedPreview int32
			if tc.mode == "split" {
				expectedPreview = 1
			}
			if failure != nil || string(data) != `{"rows":[]}` || snap.Load() != 1 || auth.Load() != 1 || security.Load() != expectedPreview {
				t.Fatalf("unexpected RPC sequence: %v", failure)
			}
		})
	}
}

func TestTransportPolicy(t *testing.T) {
	config(t)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Error("unauthorized request reached Identity")
		w.WriteHeader(401)
	}))
	defer upstream.Close()
	t.Setenv("SIMPLECHAT_IDENTITY_URL", upstream.URL)
	c := client(t)
	for _, tc := range []struct {
		kind, header, value string
		status              int
		code                string
	}{
		{"ios", "Authorization", "", 401, "invalid_session"},
		{"web", "Cookie", "", 401, "invalid_session"},
		{"web", "Authorization", "Bearer secondary", 403, "invalid_client"},
		{"web", "Origin", "https://untrusted.example", 403, "invalid_origin"},
		{"ios", "Origin", origin, 403, "invalid_client"},
		{"ios", "Cookie", "__Secure-sc-refresh=secondary", 403, "invalid_client"},
		{"ios", "X-Session-ID", "", 400, "session_id_required"},
		{"ios", "X-Session-ID", "invalid-id", 422, "invalid_request"},
		{"ios", "X-SimpleChat-Client", "invalid", 422, "invalid_request"},
	} {
		r := request(tc.kind)
		if tc.value == "" {
			r.Header.Del(tc.header)
		} else {
			r.Header.Set(tc.header, tc.value)
		}
		if _, _, e := c.Resolve(r); e == nil || e.Status != tc.status || e.Code != tc.code {
			t.Errorf("%s %s: %v", tc.kind, tc.header, e)
		}
	}
	r := request("web")
	r.Method = http.MethodPost
	if _, _, e := c.Resolve(r); e == nil || e.Code != "invalid_csrf" {
		t.Errorf("csrf: %v", e)
	}
}

func TestResolverRejectsInconsistentSessions(t *testing.T) {
	config(t)
	t.Setenv("SIMPLECHAT_INBOX_SESSION_MODE", "combined")
	for _, body := range []string{
		`{"session":` + verified + `}`,
		`{"session":null,"preview":null}`,
		`{"session":` + strings.Replace(verified, "ios", "web", 1) + `,"preview":null}`,
		`{"session":` + strings.Replace(verified, sessionID, accountID, 1) + `,"preview":null}`,
		`{"session":` + strings.Replace(verified, accountID, "bad-id", 1) + `,"preview":null}`,
		`{"session":` + strings.Replace(verified, "null", `"2026-01-02T00:00:00Z"`, 1) + `,"preview":null}`,
		`{"session":` + verified + `,"preview":null}` + strings.Repeat(" ", maxMetadata),
	} {
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { io.WriteString(w, body) }))
		t.Setenv("SIMPLECHAT_IDENTITY_URL", upstream.URL)
		id, raw, e := client(t).Resolve(request("ios"))
		upstream.Close()
		if e == nil || e.Status != 503 || id != uuid.Nil || raw != nil {
			t.Fatal("accepted inconsistent session")
		}
	}
}

func TestActivityAndReadRetries(t *testing.T) {
	for _, activity := range []bool{false, true} {
		config(t)
		t.Setenv("SIMPLECHAT_INBOX_SESSION_MODE", "combined")
		var calls atomic.Int32
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if calls.Add(1) == 1 {
				w.WriteHeader(503)
				return
			}
			fmt.Fprintf(w, `{"session":%s,"preview":null}`, verified)
		}))
		t.Setenv("SIMPLECHAT_IDENTITY_URL", upstream.URL)
		c := client(t)
		var retry, failure string
		c.SetMonitor(func(dep string) { retry = dep }, func(ctx context.Context, dep string) { failure = dep })
		r := request("ios")
		if activity {
			r.Header.Set("X-User-Activity", "1")
		}
		_, raw, e := c.Resolve(r)
		upstream.Close()
		if activity {
			if e == nil || e.Status != 503 || calls.Load() != 1 || retry != "" || failure != "http.identity" {
				t.Error("ambiguous activity update was retried")
			}
		} else if e != nil || string(raw) != "null" || calls.Load() != 2 || retry != "identity" || failure != "" {
			t.Error("passive read did not recover")
		}
	}
}

func TestInvalidSavedParameterStopsBeforePreview(t *testing.T) {
	config(t)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/internal/resolve" {
			t.Error(r.URL.Path)
		}
		io.WriteString(w, verified)
	}))
	defer upstream.Close()
	t.Setenv("SIMPLECHAT_IDENTITY_URL", upstream.URL)
	r := request("ios")
	r.URL.RawQuery = "include_saved=maybe"
	if _, _, e := client(t).Resolve(r); e == nil || e.Status != 422 || e.Code != "invalid_request" {
		t.Errorf("validation: %v", e)
	}
}

func TestUpstreamErrorPolicy(t *testing.T) {
	config(t)
	for _, tc := range []struct {
		status   int
		body     string
		expected int
		code     string
	}{
		{401, `{"code":"invalid_session","detail":"secret"}`, 401, "invalid_session"},
		{401, `{"code":"secret response"}`, 503, "service_unavailable"},
		{200, `not-json`, 503, "service_unavailable"},
		{307, "", 503, "service_unavailable"},
		{500, `{"code":"secret"}`, 503, "service_unavailable"},
		{504, "", 503, "service_unavailable"},
	} {
		var n atomic.Int32
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			n.Add(1)
			if r.Header.Get("X-Load-Trace") != "" {
				t.Error("trace forwarding without diagnostics")
			}
			w.Header().Set("Location", "/elsewhere")
			w.WriteHeader(tc.status)
			io.WriteString(w, tc.body)
		}))
		t.Setenv("SIMPLECHAT_CHAT_URL", upstream.URL)
		c := client(t)
		_, e := c.Snapshot(c.WithContext(request("ios")).Context(), []byte("{}"), false)
		upstream.Close()
		if e == nil || e.Status != tc.expected || e.Code != tc.code {
			t.Fatalf("%d: %v", tc.status, e)
		}
		if (tc.status == 504 && n.Load() != 2) || (tc.status != 504 && n.Load() != 1) {
			t.Fatalf("unexpected attempts for %d", tc.status)
		}
		w := httptest.NewRecorder()
		e.Write(w)
		if w.Code != tc.expected || w.Body.String() != `{"code":"`+tc.code+`"}` || w.Header().Get("Cache-Control") != "no-store" || w.Header().Get("X-Load-List-Failure") != "" {
			t.Error("unsafe error response")
		}
	}
}

func TestSnapshotRetryIsCountedInDiagnostics(t *testing.T) {
	config(t)
	t.Setenv("SIMPLECHAT_INBOX_DIAGNOSTICS", "1")
	var calls atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		if calls.Add(1) == 1 {
			w.WriteHeader(503)
			return
		}
		io.WriteString(w, "{}")
	}))
	defer upstream.Close()
	t.Setenv("SIMPLECHAT_CHAT_URL", upstream.URL)
	c := client(t)
	store := probe.New()
	c.SetTraces(store)
	if _, err := c.Snapshot(c.WithContext(request("ios")).Context(), []byte("{}"), false); err != nil {
		t.Fatal(err)
	}
	mux := http.NewServeMux()
	store.Register(mux)
	w := httptest.NewRecorder()
	mux.ServeHTTP(w, httptest.NewRequest("GET", "/internal/diagnostics", nil))
	var records map[string]map[string]int64
	if json.Unmarshal(w.Body.Bytes(), &records) != nil || records[traceID]["list_retry"] != 1 {
		t.Fatal("snapshot retry was not attributed to the request")
	}
}

func TestFailureProbe(t *testing.T) {
	config(t)
	t.Setenv("SIMPLECHAT_LOAD_LIST_PROBE", "1")
	t.Setenv("SIMPLECHAT_INBOX_DIAGNOSTICS", "1")
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Load-Trace") != "" {
			t.Error("malformed load trace forwarded")
		}
		w.WriteHeader(502)
		io.WriteString(w, "secret")
	}))
	defer upstream.Close()
	t.Setenv("SIMPLECHAT_CHAT_URL", upstream.URL)
	c := client(t)
	r := request("web")
	r.Header.Add("X-Load-Trace", "secret")
	ctx := c.WithContext(r).Context()
	if failureHeader(ctx) != "inbox" {
		t.Fatal("missing probe context")
	}
	_, e := c.Snapshot(ctx, []byte("{}"), true)
	if e == nil {
		t.Fatal("expected 503")
	}
	w := httptest.NewRecorder()
	e.Write(w)
	header := w.Header().Get("X-Load-List-Failure")
	if !regexp.MustCompile(`^snapshot/complete/response/502/\d+/\d+,snapshot/complete/response/502/\d+/\d+$`).MatchString(header) {
		t.Errorf("unexpected probe header %q", header)
	}
}

func TestDeadlineStopsRetries(t *testing.T) {
	config(t)
	t.Setenv("SIMPLECHAT_LOAD_LIST_PROBE", "1")
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		time.Sleep(100 * time.Millisecond)
		io.WriteString(w, "{}")
	}))
	defer upstream.Close()
	t.Setenv("SIMPLECHAT_CHAT_URL", upstream.URL)
	c := client(t)
	ctx, cancel := context.WithTimeout(c.WithContext(request("ios")).Context(), 20*time.Millisecond)
	defer cancel()
	if _, e := c.Snapshot(ctx, []byte("{}"), true); e == nil || e.Status != 503 || !strings.Contains(e.attempts, "/timeout/") || strings.Contains(e.attempts, ",") {
		t.Fatalf("unexpected deadline result %+v", e)
	}
}

func TestRejectUnsafeConfig(t *testing.T) {
	for key, value := range map[string]string{
		"SESSION_OWNER": "session", "INBOX_SESSION_MODE": "unknown", "INBOX_SNAPSHOT_OWNER": "identity",
		"WEB_ORIGIN": "http://example.test", "CHAT_URL": "https://chat.test/path", "IDENTITY_URL": "https://username@identity.test",
		"INBOX_RPC_KEY": "too-short", "INBOX_IDENTITY_RPC_KEY": chatKey, "INTERNAL_TOKEN": identityKey,
	} {
		config(t)
		t.Setenv("SIMPLECHAT_"+key, value)
		if c, err := New(); err == nil {
			c.Close()
			t.Errorf("accepted %s", key)
		}
	}
	for _, name := range []string{"INBOX_IDENTITY_RPC_KEY", "CHAT_WRITE_IDENTITY_RPC_KEY", "INBOX_RPC_KEY"} {
		config(t)
		t.Setenv("SIMPLECHAT_INBOX_SESSION_MODE", "combined")
		t.Setenv("SIMPLECHAT_"+name, sessionKey)
		if c, err := New(); err == nil {
			c.Close()
			t.Errorf("accepted a Session credential shared with %s", name)
		}
	}
}

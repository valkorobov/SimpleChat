package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"simplechat/chat-read/internal/query"
)

const (
	id     = "dcf57808-e54b-4732-be95-d7f1a4692f1e"
	origin = "https://chat.test"
	key    = "12345678901234567890123456789012"
	path   = "/v1/chats/" + id + "/messages"
)

func TestSession(t *testing.T) {
	for _, test := range []struct {
		name   string
		web    bool
		change func(http.Header)
		code   string
	}{
		{"ios", false, func(h http.Header) {}, ""},
		{"web", true, func(h http.Header) {}, ""},
		{"csrf", true, func(h http.Header) { h.Add("X-CSRF-Protection", "1") }, "invalid_csrf"},
		{"wrong origin", true, func(h http.Header) { h.Set("Origin", origin+".other") }, "invalid_origin"},
		{"ios browser", false, func(h http.Header) { h.Set("Sec-Fetch-Site", "same-origin") }, "invalid_client"},
		{"ios cookie", false, func(h http.Header) { h.Set("Cookie", refreshCookie+"=r") }, "invalid_client"},
		{"double auth", false, func(h http.Header) { h.Add("Authorization", "Bearer b") }, "invalid_session"},
		{"double session", false, func(h http.Header) { h.Add("X-Session-Id", id) }, "invalid_session"},
		{"double client", false, func(h http.Header) { h.Add("X-Simplechat-Client", "ios") }, "invalid_client"},
		{"no session", false, func(h http.Header) { h.Del("X-Session-Id") }, "session_id_required"},
		{"no client", true, func(h http.Header) { h.Del("X-Simplechat-Client") }, "invalid_request"},
	} {
		t.Run(test.name, func(t *testing.T) {
			r := httptest.NewRequest("POST", "/", nil)
			r.RemoteAddr = "127.0.0.2:9876"
			h := r.Header
			h.Set("X-Forwarded-For", "192.0.2.1")
			h.Set("X-Session-Id", id)
			h.Set("X-User-Activity", "1")
			if test.web {
				h.Set("X-SimpleChat-Client", "web")
				h.Set("Origin", origin)
				h.Set("Cookie", accessCookie+"=access")
				h.Set("X-CSRF-Protection", "1")
			} else {
				h.Set("X-SimpleChat-Client", "ios")
				h.Set("Authorization", "Bearer access")
			}
			test.change(h)
			req, err := session(r, origin)
			if test.code != "" {
				if err == nil || err.Error() != test.code {
					t.Fatalf("expected %s, got %v", test.code, err)
				}
			} else if err != nil || req.ExpectedID != id || req.AccessToken != "access" || !req.Activity || *req.IP != "127.0.0.2" {
				t.Fatalf("invalid resolve request %v", err)
			}
		})
	}
}

func TestResolver(t *testing.T) {
	for _, test := range []struct {
		status   int
		activity bool
		calls    int32
		code     string
	}{{503, false, 2, ""}, {503, true, 1, "service_unavailable"}, {401, false, 1, "invalid_session"}, {307, false, 1, "service_unavailable"}, {200, false, 1, "service_unavailable"}} {
		var calls atomic.Int32
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path != "/internal/resolve" || r.Method != "POST" || r.Header.Get("X-Internal-Token") != key || r.Header.Get("Authorization") != "" {
				t.Error("wrong RPC scope")
			}
			var req sessionRequest
			if json.NewDecoder(r.Body).Decode(&req) != nil || req.ExpectedID != id || req.Activity != test.activity {
				t.Error("wrong session payload")
			}
			if calls.Add(1) == 1 {
				w.Header().Set("Location", "/redirect")
				w.WriteHeader(test.status)
				fmt.Fprint(w, `{"code":"invalid_session"}`)
			} else {
				fmt.Fprintf(w, `{"client":"ios","account_id":"%s","session_id":"%s","generation":1,"revoked_at":null,"created_at":"2026-01-01T00:00:00Z","access_expires_at":"2026-01-01T00:00:00Z","last_user_activity_at":"2026-01-01T00:00:00Z"}`, id, id)
			}
		}))
		resolver, err := NewResolver(upstream.URL, key, nil, nil)
		if err != nil {
			t.Fatal(err)
		}
		result, err := resolver.ResolveSession(context.Background(), sessionRequest{Client: "ios", ExpectedID: id, Activity: test.activity})
		resolver.Close()
		upstream.Close()
		if calls.Load() != test.calls {
			t.Fatalf("%d: got %d attempts", test.status, calls.Load())
		}
		if test.code == "" {
			if result != id || err != nil {
				t.Fatal(err)
			}
		} else if err == nil || err.Error() != test.code || result != "" {
			t.Fatalf("expected %s, got %v", test.code, err)
		}
	}
}

func TestRejectedBeforeDatabase(t *testing.T) {
	handler := (&Server{inboxKey: key}).Handler()
	for _, test := range []struct {
		method, path string
		tokens       []string
		status       int
	}{
		{"POST", path, nil, 405},
		{"GET", path, nil, 422},
		{"GET", "/v1/chats", nil, 404},
		{"POST", "/internal/inbox/snapshot", nil, 403},
		{"POST", "/internal/inbox/snapshot", []string{key, key}, 403},
		{"POST", "/internal/inbox/snapshot-v2", []string{key + "x"}, 403},
		{"POST", "/internal/inbox/snapshot-v2", []string{key}, 422},
	} {
		rec := httptest.NewRecorder()
		r := httptest.NewRequest(test.method, test.path, strings.NewReader("{}"))
		for _, token := range test.tokens {
			r.Header.Add("X-Internal-Token", token)
		}
		handler.ServeHTTP(rec, r)
		if rec.Header().Get("Cache-Control") != "no-store" || rec.Header().Get("X-Content-Type-Options") != "nosniff" || rec.Code != test.status {
			t.Errorf("%s %s: %d", test.method, test.path, rec.Code)
		}
	}
}

func TestLimitCoercionDoesNotRelaxCursors(t *testing.T) {
	for raw, want := range map[string]int{"1.0": 1, "1_0": 10, "%201": 1, "01.00": 1} {
		r := httptest.NewRequest("GET", "/?after=0&limit="+raw, nil)
		if _, limit, err := page(r, "after", 100, 200); err != nil || limit != want {
			t.Errorf("%s: %d %v", raw, limit, err)
		}
		if _, _, err := page(httptest.NewRequest("GET", "/?after="+raw, nil), "after", 100, 200); err == nil {
			t.Errorf("accepted cursor %s", raw)
		}
	}
}

func TestBadInput(t *testing.T) {
	for _, raw := range []string{"before=01", "before=-1", "before=0", "before=9223372036854775808", "limit=101", "limit=0", "limit=1__0", "limit=1.1", "limit=1e2"} {
		if _, err := history(httptest.NewRequest("GET", "/?"+raw, nil), id, id); err == nil {
			t.Error(raw)
		}
	}
	for _, raw := range []string{"", "after=01", "after=-1", "after=0&limit=201"} {
		if _, err := events(httptest.NewRequest("GET", "/?"+raw, nil), id, id); err == nil {
			t.Error(raw)
		}
	}
	for _, raw := range []string{`{"message_ids":[]}`, `{"message_ids":["` + id + `"],"other":[]}`, `{"message_ids":["bad-id"]}`, `{}{}`} {
		r := httptest.NewRequest("POST", "/", strings.NewReader(raw))
		r.Header.Set("X-Membership-Id", id)
		if _, err := origins(r, id, id); err == nil {
			t.Error(raw)
		}
	}
	for _, raw := range []string{`{}`, `{"account_id":"` + id + `","known":null}`, `{"account_id":"` + id + `","known":{"` + id + `":["` + id + `",null,0]}}`} {
		if _, err := snapshot(httptest.NewRequest("POST", "/", strings.NewReader(raw)), false); err == nil {
			t.Error(raw)
		}
	}
}

func TestResponseHidesErrors(t *testing.T) {
	rec := httptest.NewRecorder()
	respond(rec, nil, fmt.Errorf("private connection string"))
	if rec.Code != 503 || rec.Body.String() != `{"code":"service_unavailable"}` {
		t.Error("unexpected failure body")
	}
	rec = httptest.NewRecorder()
	respond(rec, nil, query.Fail(404, "chat_not_found"))
	if rec.Code != 404 || rec.Body.String() != `{"code":"chat_not_found"}` {
		t.Error("unexpected public body")
	}
}

func TestSessionRoutingKeepsProfileInIdentity(t *testing.T) {
	sessionKey := strings.Repeat("s", 64)
	profileKey := strings.Repeat("p", 64)
	var checked, profiles atomic.Int32
	api := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		profiles.Add(1)
		if r.URL.Path != "/internal/profiles/snapshot" || r.Header.Get("X-Internal-Token") != profileKey {
			t.Error("session request or credential sent to profile service")
		}
		fmt.Fprint(w, "[]")
	}))
	defer api.Close()
	worker := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		checked.Add(1)
		if r.URL.Path != "/internal/resolve" || r.Header.Get("X-Internal-Token") != sessionKey {
			t.Error("incorrect route or session credential")
		}
		w.WriteHeader(503)
	}))
	defer worker.Close()
	t.Setenv("SIMPLECHAT_SESSION_OWNER", "session")
	t.Setenv("SIMPLECHAT_SESSION_URL", worker.URL)
	t.Setenv("SIMPLECHAT_SESSION_RPC_KEY", sessionKey)
	resolver, err := NewResolver(api.URL, key, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer resolver.Close()
	if _, err := resolver.ResolveSession(t.Context(), sessionRequest{Activity: true}); err == nil {
		t.Error("Session unavailable should fail")
	}
	if _, err := resolver.ProfileSnapshot(t.Context(), profileKey, []string{id}); err != nil {
		t.Fatal(err)
	}
	if checked.Load() != 1 || profiles.Load() != 1 {
		t.Fatal("unexpected fallback or retry")
	}
	for _, tc := range [][3]string{{"session", worker.URL, key}, {"session", worker.URL, ""}, {"session", worker.URL + "/invalid", sessionKey}, {"unknown", worker.URL, sessionKey}} {
		t.Setenv("SIMPLECHAT_SESSION_OWNER", tc[0])
		t.Setenv("SIMPLECHAT_SESSION_URL", tc[1])
		t.Setenv("SIMPLECHAT_SESSION_RPC_KEY", tc[2])
		if _, err := NewResolver(api.URL, key, nil, nil); err == nil {
			t.Error("accepted invalid Session configuration")
		}
	}
}

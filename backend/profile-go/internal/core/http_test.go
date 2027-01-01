package core

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/google/uuid"

	"simplechat/chat-read/shared"
)

const (
	actorID   = "00000000-0000-4000-8000-000000000001"
	sessionID = "00000000-0000-4000-8000-000000000002"
	origin    = "https://example.test"
)

var (
	profileKey = strings.Repeat("p", 32)
	sessionKey = strings.Repeat("s", 32)
)

func service(t *testing.T, owner string, identity, session http.HandlerFunc) *Service {
	t.Helper()
	peer := func(key string, h http.HandlerFunc) string {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Header.Get("X-Internal-Token") != key || r.Method != "POST" || r.Header.Get("Content-Type") != "application/json" {
				t.Error("internal request with missing or wrong credential or transport")
			}
			if h == nil {
				t.Errorf("unexpected RPC to %s", r.URL.Path)
				w.WriteHeader(500)
				return
			}
			h(w, r)
		}))
		t.Cleanup(srv.Close)
		return srv.URL
	}
	t.Setenv("SIMPLECHAT_WEB_ORIGIN", origin)
	t.Setenv("SIMPLECHAT_PROFILE_RPC_KEY", profileKey)
	t.Setenv("SIMPLECHAT_SESSION_RPC_KEY", sessionKey)
	t.Setenv("SIMPLECHAT_SESSION_OWNER", owner)
	t.Setenv("SIMPLECHAT_SESSION_URL", peer(sessionKey, session))
	t.Setenv("SIMPLECHAT_IDENTITY_URL", peer(profileKey, identity))
	s, err := NewService(nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(s.Close)
	return s
}

func request(path, client string) *http.Request {
	r := httptest.NewRequest("GET", path, nil)
	r.Header.Set("X-SimpleChat-Client", client)
	r.Header.Set("X-Session-Id", sessionID)
	if client == "web" {
		r.Header.Set("Origin", origin)
		r.AddCookie(&http.Cookie{Name: "__Host-sc-access", Value: "access"})
	} else {
		r.Header.Set("Authorization", "Bearer access")
	}
	return r
}

func check(t *testing.T, s *Service, r *http.Request, status int, code string) *httptest.ResponseRecorder {
	t.Helper()
	w := httptest.NewRecorder()
	s.Handler().ServeHTTP(w, r)
	if w.Code != status || w.Header().Get("Content-Type") != "application/json" ||
		w.Header().Get("Cache-Control") != "no-store" || w.Header().Get("X-Content-Type-Options") != "nosniff" {
		t.Fatalf("status %d, want %d, headers %v, response %s", w.Code, status, w.Header(), w.Body.String())
	}
	if code != "" && w.Body.String() != fmt.Sprintf(`{"code":%q}`, code) {
		t.Fatalf("response %s, expected %s", w.Body.String(), code)
	}
	return w
}

func resolve(t *testing.T, w http.ResponseWriter, r *http.Request) shared.SessionRequest {
	t.Helper()
	var in shared.SessionRequest
	if r.URL.Path != "/internal/resolve" || json.NewDecoder(r.Body).Decode(&in) != nil ||
		in.AccessToken != "access" || in.ExpectedID != sessionID || in.IP == nil || *in.IP != "192.0.2.1" {
		t.Error("invalid resolve request")
	}
	now := time.Now().UTC()
	write(w, 200, map[string]any{
		"account_id": actorID, "client": in.Client, "session_id": sessionID, "generation": 1,
		"last_user_activity_at": now, "access_expires_at": now.Add(time.Hour), "created_at": now, "revoked_at": nil,
	})
	return in
}

func TestPublicRoutes(t *testing.T) {
	for _, owner := range []string{"identity", "session"} {
		t.Run(owner, func(t *testing.T) {
			var resolved, lookedUp atomic.Int32
			session := func(w http.ResponseWriter, r *http.Request) {
				in := resolve(t, w, r)
				if in.Activity != (in.Client == "web") {
					t.Error("unexpected activity")
				}
				resolved.Add(1)
			}
			s := service(t, owner, func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path == "/internal/resolve" && owner == "identity" {
					session(w, r)
					return
				}
				var fields map[string]string
				if r.URL.Path != "/internal/profiles/lookup" || json.NewDecoder(r.Body).Decode(&fields) != nil || len(fields) != 1 {
					t.Error("invalid lookup request")
				}
				n := lookedUp.Add(1)
				if n == 1 && fields["account_id"] != actorID || n == 2 && fields["username"] != "avatar" {
					t.Error("unexpected profile lookup")
				}
				write(w, 200, Entry{uuid.MustParse(actorID), "avatar", "Вадим 👋", int64(n)})
			}, session)
			for _, r := range []*http.Request{request("/v1/me", "ios"), request(lookupPrefix+"%40AvAtAr", "web")} {
				r.Header.Set("X-Forwarded-For", "203.0.113.1")
				if r.Header.Get("X-SimpleChat-Client") == "web" {
					r.Header.Set("X-User-Activity", "1")
				}
				w := check(t, s, r, 200, "")
				for _, key := range []string{"X-Load-Resolve-Us", "X-Load-Lookup-Us"} {
					if (w.Header().Get(key) != "") != s.loadTimings {
						t.Errorf("unexpected timing header %s", key)
					}
				}
				s.loadTimings = true
				if w.Body.String() != `{"account_id":"`+actorID+`","username":"avatar","display_name":"Вадим 👋"}` {
					t.Fatalf("public profile changed or leaked internal fields: %s", w.Body.String())
				}
			}
			for _, name := range []string{"a_b", "@a-bb", "@@avatar", "@привет", strings.Repeat("z", 33)} {
				check(t, s, request(lookupPrefix+name, "ios"), 422, "invalid_username")
			}
			if resolved.Load() != 7 || lookedUp.Load() != 2 {
				t.Errorf("resolver calls %d, lookups %d", resolved.Load(), lookedUp.Load())
			}
		})
	}
}

func TestAdmissionBeforeRPC(t *testing.T) {
	s := service(t, "session", nil, nil)
	w := check(t, s, httptest.NewRequest("GET", "/health", nil), 200, "")
	if w.Body.String() != `{"service":"profile"}` {
		t.Fatal("invalid health response")
	}
	check(t, s, httptest.NewRequest("GET", "/internal/profiles/export", nil), 404, "")
	check(t, s, httptest.NewRequest("PATCH", "/v1/me", nil), 405, "")
	check(t, s, httptest.NewRequest("HEAD", lookupPrefix+"name", nil), 405, "")
	check(t, s, httptest.NewRequest("GET", lookupPrefix+"name%2Fmore", nil), 404, "")
	check(t, s, httptest.NewRequest("GET", "/v1/me", nil), 422, "invalid_request")
	r := request("/v1/me", "web")
	r.Header.Set("Origin", "https://wrong.test")
	check(t, s, r, 403, "invalid_origin")
	r = request("/v1/me", "ios")
	r.Header.Add("X-Session-Id", sessionID)
	check(t, s, r, 401, "invalid_session")
	r = request("/v1/me", "ios")
	r.Header.Add("X-SimpleChat-Client", "ios")
	check(t, s, r, 400, "invalid_client")
	r = request("/v1/me", "web")
	r.Header.Set("Authorization", "Bearer unexpected")
	check(t, s, r, 403, "invalid_client")
	r = request("/v1/me", "ios")
	r.Header.Del("X-Session-Id")
	check(t, s, r, 400, "session_id_required")
}

func TestSlashRedirectBeforeAuthentication(t *testing.T) {
	s := service(t, "session", nil, nil)
	for path, want := range map[string]string{
		"/v1/me/":                              "/v1/me",
		"/health//":                            "/health",
		lookupPrefix + "%40AvAtAr//?a=1&b=%2F": lookupPrefix + "@AvAtAr?a=1&b=%2F",
		lookupPrefix + "test%3F%23%0D%0A/":     lookupPrefix + "test%3F%23%0D%0A",
	} {
		r := httptest.NewRequest("GET", "https://untrusted.test"+path, nil)
		w := httptest.NewRecorder()
		s.Handler().ServeHTTP(w, r)
		if w.Code != http.StatusTemporaryRedirect || w.Header().Get("Location") != want || w.Body.Len() != 0 ||
			w.Header().Get("Cache-Control") != "no-store" || w.Header().Get("X-Content-Type-Options") != "nosniff" {
			t.Fatalf("unexpected redirect for %q: %d %v", path, w.Code, w.Header())
		}
	}
	for _, path := range []string{lookupPrefix, lookupPrefix + "name/other/", "//untrusted.test/"} {
		check(t, s, httptest.NewRequest("GET", path, nil), 404, "")
	}
}

func TestResolverRetryAndRevocation(t *testing.T) {
	var count atomic.Int32
	s := service(t, "session", nil, func(w http.ResponseWriter, r *http.Request) {
		if count.Add(1) < 3 {
			w.WriteHeader(503)
		} else {
			fail(w, 401, "invalid_session")
		}
	})
	r := request("/v1/me", "ios")
	r.Header.Set("X-User-Activity", "1")
	check(t, s, r, 503, "service_unavailable")
	if count.Load() != 1 {
		t.Fatal("repeated activity update")
	}
	check(t, s, request("/v1/me", "ios"), 401, "invalid_session")
	if count.Load() != 3 {
		t.Fatal("passive check not retried")
	}
}

func TestSearchLimitOrder(t *testing.T) {
	t.Setenv("SIMPLECHAT_LOOKUP_PER_MINUTE", "2")
	t.Setenv("SIMPLECHAT_ACCOUNT_LOOKUP_PER_MINUTE", "1")
	s := service(t, "session", func(w http.ResponseWriter, r *http.Request) {
		fail(w, 404, "profile_not_found")
	}, func(w http.ResponseWriter, r *http.Request) { resolve(t, w, r) })
	check(t, s, request(lookupPrefix+"unkn", "ios"), 404, "profile_not_found")
	w := check(t, s, request(lookupPrefix+"name", "ios"), 429, "rate_limited")
	if w.Header().Get("Retry-After") != "60" {
		t.Fatal("wrong account retry")
	}
	r := httptest.NewRequest("GET", lookupPrefix+"other", nil)
	r.Header.Set("X-Forwarded-For", "203.0.113.2")
	w = check(t, s, r, 429, "rate_limited")
	if w.Header().Get("Retry-After") != "30" {
		t.Fatal("wrong peer retry")
	}
	r.RemoteAddr = "192.0.2.2:90"
	check(t, s, r, 422, "invalid_request")
	check(t, s, request("/v1/me", "ios"), 404, "profile_not_found")
}

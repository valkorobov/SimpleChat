package core

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/google/uuid"
)

var (
	identityKey  = strings.Repeat("a", 32)
	sessionKey   = strings.Repeat("b", 32)
	peersKey     = strings.Repeat("c", 32)
	heartbeatKey = strings.Repeat("d", 32)
)

func environment(t *testing.T, chat string) {
	t.Helper()
	t.Setenv("SIMPLECHAT_SERVICE", "presence")
	t.Setenv("SIMPLECHAT_WEB_ORIGIN", "https://example.test")
	t.Setenv("SIMPLECHAT_PRESENCE_IDENTITY_RPC_KEY", identityKey)
	t.Setenv("SIMPLECHAT_CHAT_URL", chat)
	t.Setenv("SIMPLECHAT_PRESENCE_RPC_KEY", peersKey)
	t.Setenv("SIMPLECHAT_HEARTBEAT_RPC_KEY", heartbeatKey)
	t.Setenv("SIMPLECHAT_SESSION_OWNER", "identity")
	t.Setenv("SIMPLECHAT_SESSION_RPC_KEY", sessionKey)
}

func exercise(t *testing.T, s *Service, r *http.Request, status int) string {
	t.Helper()
	out := httptest.NewRecorder()
	s.Handler().ServeHTTP(out, r)
	if out.Code != status || out.Header().Get("Cache-Control") != "no-store" || out.Header().Get("X-Content-Type-Options") != "nosniff" {
		t.Fatalf("%s %s: got %d %q, want %d", r.Method, r.URL.Path, out.Code, out.Body.String(), status)
	}
	return strings.TrimSpace(out.Body.String())
}

func TestSnapshotPassiveAndAuthorized(t *testing.T) {
	for _, owner := range []string{"identity", "session"} {
		t.Run(owner, func(t *testing.T) {
			actor, session := uuid.NewString(), uuid.NewString()
			var resolves, lookups atomic.Int32
			resolver := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				resolves.Add(1)
				var body map[string]any
				key := identityKey
				if owner == "session" {
					key = sessionKey
				}
				if r.Method != "POST" || r.URL.Path != "/internal/resolve" || r.Header.Get("X-Internal-Token") != key ||
					json.NewDecoder(r.Body).Decode(&body) != nil || body["activity"] != false || body["expected_id"] != session {
					t.Error("incorrect session credential, activity or route")
				}
				if body["access_token"] != "access" {
					respond(w, 401, map[string]string{"code": "invalid_session"})
					return
				}
				now := time.Now().UTC()
				respond(w, 200, map[string]any{"account_id": actor, "session_id": session, "client": body["client"], "generation": 0,
					"created_at": now, "access_expires_at": now.Add(time.Hour), "last_user_activity_at": now, "revoked_at": nil})
			}))
			defer resolver.Close()
			chat := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var body map[string]string
				if r.Method != "POST" || r.URL.Path != "/internal/realtime/peers" || r.Header.Get("X-Internal-Token") != peersKey ||
					json.NewDecoder(r.Body).Decode(&body) != nil || len(body) != 1 || body["account_id"] != actor {
					t.Error("incorrect Chat credential, actor or route")
				}
				switch lookups.Add(1) {
				case 1, 2:
					respond(w, 200, contacts{})
				case 3:
					respond(w, 200, contacts{uuid.NewString(): "invalid"})
				default:
					respond(w, 503, map[string]string{"code": "unavailable"})
				}
			}))
			defer chat.Close()
			environment(t, chat.URL)
			t.Setenv("SIMPLECHAT_SESSION_OWNER", owner)
			// The unselected owner is deliberately unreachable.
			t.Setenv("SIMPLECHAT_"+strings.ToUpper(owner)+"_URL", resolver.URL)
			s, err := configured(nil)
			if err != nil {
				t.Fatal(err)
			}
			defer s.Close()
			request := func(client string) *http.Request {
				r := httptest.NewRequest("GET", publicPath+"?account_id="+uuid.NewString(), nil)
				r.Header.Set("X-SimpleChat-Client", client)
				r.Header.Set("X-Session-Id", session)
				r.Header.Set("X-User-Activity", "1")
				if client == "ios" {
					r.Header.Set("Authorization", "Bearer access")
				} else {
					r.Header.Set("Cookie", "__Host-sc-access=access")
					r.Header.Set("Origin", s.origin)
				}
				return r
			}
			for _, client := range []string{"ios", "web"} {
				var result page
				body := exercise(t, s, request(client), 200)
				if json.Unmarshal([]byte(body), &result) != nil || result.ServerTime.IsZero() || result.Items == nil || len(result.Items) != 0 {
					t.Fatal(body)
				}
			}
			r := request("web")
			r.Header.Set("Origin", "https://invalid.test")
			exercise(t, s, r, 403)
			r = request("ios")
			r.Header.Set("Authorization", "Bearer expired")
			if got := exercise(t, s, r, 401); got != `{"code":"invalid_session"}` {
				t.Fatal(got)
			}
			if got := exercise(t, s, request("ios"), 503); got != `{"code":"presence_unavailable"}` {
				t.Fatal(got)
			}
			if got := exercise(t, s, request("ios"), 503); got != `{"code":"service_unavailable"}` {
				t.Fatal(got)
			}
			if resolves.Load() != 5 || lookups.Load() != 5 {
				t.Errorf("resolution=%d chat=%d", resolves.Load(), lookups.Load())
			}
		})
	}
}

func privateRequest(path, body string, keys ...string) *http.Request {
	r := httptest.NewRequest("POST", path, strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json")
	for _, key := range keys {
		r.Header.Add("X-Internal-Token", key)
	}
	return r
}

func TestHeartbeatContract(t *testing.T) {
	now := time.Date(2027, 1, 1, 0, 0, 0, 0, time.UTC)
	s := &Service{heartbeatKey: heartbeatKey, now: func() time.Time { return now }}
	id := uuid.NewString()
	for _, path := range []string{connectPath, disconnectPath, renewPath} {
		for _, keys := range [][]string{nil, {identityKey}, {sessionKey}, {peersKey}, {heartbeatKey, heartbeatKey}} {
			if got := exercise(t, s, privateRequest(path, "{}", keys...), 403); got != `{"code":"forbidden"}` {
				t.Error(got)
			}
		}
		for _, body := range []string{"", "{}", `{"junk":true}`, `{"ids":[]}`, `{"ids":[null]}`, `{"ids":["bad"]}`, `{"ids":["` + id + `"],"extra":42}`} {
			if got := exercise(t, s, privateRequest(path, body, heartbeatKey), 422); got != `{"code":"invalid_request"}` {
				t.Error(got)
			}
		}
	}
	for _, lost := range []string{`"false"`, "1", "null", "[]", "{}"} {
		exercise(t, s, privateRequest(disconnectPath, `{"connection_id":"`+id+`","lost":`+lost+"}", heartbeatKey), 422)
	}
	exercise(t, s, privateRequest(disconnectPath, `{"Connection_Id":"`+id+`","lost":true}`, heartbeatKey), 422)
	ids := slices.Repeat([]string{id}, 501)
	body, _ := json.Marshal(map[string][]string{"ids": ids})
	exercise(t, s, privateRequest(renewPath, string(body), heartbeatKey), 422)
	reg := func(at string) *http.Request {
		return privateRequest(connectPath, fmt.Sprintf(`{"account_id":%q,"connection_id":%q,"confirmed_at":%s}`, id, id, at), heartbeatKey)
	}
	for _, at := range []string{`"2027-01-01T00:00:00"`, `""`, `"NaN"`, "null", "false", "{}", `"bad"`} {
		exercise(t, s, reg(at), 422)
	}
	for _, at := range []string{`"2026-12-31T23:59:30Z"`, `"2027-01-01T01:00:05.000001+01:00"`, "0", "1672571234987"} {
		if got := exercise(t, s, reg(at), 200); got != "false" {
			t.Errorf("accepted %s", at)
		}
	}
	exercise(t, s, httptest.NewRequest("GET", renewPath, nil), 405)
	exercise(t, s, httptest.NewRequest("GET", "/v1/presence/", nil), 307)
	exercise(t, s, httptest.NewRequest("GET", "/internal/presence", nil), 404)
}

func TestRedisNamespace(t *testing.T) {
	environment(t, "http://chat:8000")
	for _, test := range []struct {
		listen, prefix string
		ok             bool
	}{
		{":8000", "", true},
		{":8000", "test:{" + uuid.NewString() + "}:", false},
		{"127.0.0.1:8000", "test:{invalid}:", false},
		{"127.0.0.1:8000", "test:{" + uuid.NewString() + "}:", true},
	} {
		t.Setenv("SIMPLECHAT_PRESENCE_LISTEN", test.listen)
		t.Setenv("SIMPLECHAT_TEST_PRESENCE_PREFIX", test.prefix)
		s, err := configured(nil)
		if (err == nil) != test.ok {
			t.Fatalf("listener %s prefix %q: %v", test.listen, test.prefix, err)
		}
		if s == nil {
			continue
		}
		s.Close()
		prefix, channel := "simplechat:{presence}:", "simplechat_chat_changes"
		if test.prefix != "" {
			prefix, channel = test.prefix, test.prefix+"channel"
		}
		if s.channel != channel || s.keys(connection{})[0] != prefix+"index" {
			t.Fatal("wrong Redis namespace")
		}
	}
}

func TestCredentialIsolation(t *testing.T) {
	for k, v := range map[string]string{"SERVICE": "realtime", "WEB_ORIGIN": "http://localhost", "CHAT_URL": "http://chat:8000/path",
		"SESSION_OWNER": "invalid", "HEARTBEAT_RPC_KEY": peersKey, "PRESENCE_RPC_KEY": identityKey, "PRESENCE_IDENTITY_RPC_KEY": "short", "SESSION_RPC_KEY": peersKey} {
		t.Run(k, func(t *testing.T) {
			environment(t, "http://chat:8000")
			t.Setenv("SIMPLECHAT_SESSION_OWNER", "session")
			t.Setenv("SIMPLECHAT_"+k, v)
			if s, err := configured(nil); err == nil {
				s.Close()
				t.Fatal("invalid configuration accepted")
			}
		})
	}
	t.Setenv("SIMPLECHAT_DATABASE_URL", "postgresql://sc_realtime@db/chat_db")
	if s, err := New(t.Context(), nil); err == nil {
		s.Close()
		t.Fatal("wrong owner")
	}
}

func TestAwareTimestamp(t *testing.T) {
	want := time.Date(2027, 1, 1, 10, 0, 0, 0, time.UTC)
	for _, value := range []any{
		"2027-01-01T10:00:00Z", "2027-01-01 10:00Z", "2027-01-01t10:00z",
		"2027-01-01T13:00:00+0300", "2027-01-01T07:00:00−03:00",
		want.Unix(), want.UnixMilli(),
	} {
		raw, _ := json.Marshal(value)
		if got, ok := timestamp(raw); !ok || !got.Equal(want) {
			t.Errorf("%v parsed as %v", value, got)
		}
	}
	for _, value := range []string{
		"2027-01-01T10:00:00+24:00", "2027-01-01T10:00:00+00:60",
		"2027-02-29T10:00:00Z", "2027-01-01T10:00", "1_000", "1e3",
	} {
		raw, _ := json.Marshal(value)
		if _, ok := timestamp(raw); ok {
			t.Errorf("accepted %q", value)
		}
	}
}

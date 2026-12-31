package core

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/google/uuid"
)

const (
	sid      = "83be35e8-4222-4c0f-b4f3-a96c37da3dae"
	account  = "f1e0e6eb-5ace-4728-9ac7-dce6ca971e1c"
	verified = `{"account_id":"` + account + `","session_id":"` + sid + `","client":"ios","generation":2,"last_user_activity_at":"2026-01-02T00:00:00Z","created_at":"2026-01-01T00:00:00Z","access_expires_at":"2099-01-01T00:00:00Z","revoked_at":null}`
)

type transport func(*http.Request) *http.Response

func (f transport) RoundTrip(r *http.Request) (*http.Response, error) {
	if r.Body != nil {
		defer r.Body.Close()
	}
	return f(r), nil
}

func reply(code int, body string) *http.Response {
	return &http.Response{StatusCode: code, Header: make(http.Header), Body: io.NopCloser(strings.NewReader(body))}
}

func request(client string) *http.Request {
	r := httptest.NewRequest("PUT", "/v1/notifications/device", nil)
	r.RemoteAddr = "192.0.2.1:8080"
	r.Header.Set("X-Forwarded-For", "192.0.2.2")
	r.Header.Set("X-SimpleChat-Client", client)
	r.Header.Set("X-Session-Id", sid)
	r.Header.Set("X-User-Activity", "1")
	r.Header.Set("X-Internal-Token", "untrusted")
	if client == "ios" {
		r.Header.Set("Authorization", "Bearer user-access")
	} else {
		r.Header.Set("Cookie", "__Host-sc-access=user-access")
		r.Header.Set("Origin", "https://web.test")
		r.Header.Set("X-CSRF-Protection", "1")
	}
	return r
}

func checkRPC(t *testing.T, r *http.Request, url, key string) {
	t.Helper()
	if r.Method != "POST" || r.URL.String() != url || r.Header.Get("Content-Type") != "application/json" ||
		len(r.Header.Values("X-Internal-Token")) != 1 || r.Header.Get("X-Internal-Token") != key {
		t.Fatal("wrong RPC destination, method or credential")
	}
	for _, h := range []string{"Authorization", "Cookie", "Origin", "X-Forwarded-For", "X-User-Activity"} {
		if len(r.Header.Values(h)) != 0 {
			t.Fatalf("forwarded public %s header", h)
		}
	}
}

func TestAuthAndLiveCheckUseSeparateCredentials(t *testing.T) {
	for _, tc := range []struct{ owner, client string }{{"identity", "ios"}, {"session", "web"}, {"session", "ios"}} {
		t.Run(tc.owner+"-"+tc.client, func(t *testing.T) {
			c := testClient(t, tc.owner)
			authKey := c.internalKey
			if tc.owner == "session" {
				authKey = c.sessionKey
			}
			s := Service{RPC: c}
			calls := 0
			c.http.Transport = transport(func(r *http.Request) *http.Response {
				calls++
				var payload map[string]any
				if json.NewDecoder(r.Body).Decode(&payload) != nil {
					t.Fatal("invalid RPC body")
				}
				if calls == 1 {
					checkRPC(t, r, "https://"+tc.owner+".test/internal/resolve", authKey)
					if len(payload) != 5 || payload["access_token"] != "user-access" || payload["expected_id"] != sid ||
						payload["client"] != tc.client || payload["activity"] != false || payload["ip"] != "192.0.2.1" {
						t.Fatal("incorrect passive resolver request")
					}
					return reply(200, strings.Replace(verified, "ios", tc.client, 1))
				}
				checkRPC(t, r, "https://identity.test/internal/push/session", c.internalKey)
				if len(payload) != 4 || payload["session_id"] != sid || payload["account_id"] != account || payload["client"] != tc.client {
					t.Fatal("wrong live check")
				}
				if calls == 2 && payload["generation"] == float64(2) {
					return reply(200, "true")
				}
				if calls == 3 && payload["generation"] == nil {
					return reply(200, "false")
				}
				t.Fatal("incorrect generation or extra HTTP request")
				return nil
			})
			actor, e := s.Auth(request(tc.client))
			if e != nil || actor != (Actor{uuid.MustParse(account), uuid.MustParse(sid), 2, tc.client}) {
				t.Fatal("resolver returned an unexpected actor", e)
			}
			ok, err := s.Allowed(t.Context(), actor.Account, actor.Session, actor.Client, &actor.Generation)
			if !ok || err != nil {
				t.Fatal("live check failed", err)
			}
			ok, err = s.Allowed(t.Context(), actor.Account, actor.Session, actor.Client, nil)
			if ok || err != nil || calls != 3 {
				t.Fatal("failed to preserve negative response", err)
			}
		})
	}
}

func TestAuthRejectsBeforeRPC(t *testing.T) {
	s := Service{RPC: testClient(t, "session")}
	s.RPC.http.Transport = transport(func(*http.Request) *http.Response { t.Fatal("resolver called"); return nil })
	for _, tc := range []struct {
		client, header, value string
		want                  Error
	}{
		{"ios", "X-Session-Id", sid, Error{401, "invalid_session"}},
		{"ios", "Authorization", "Bearer other", Error{401, "invalid_session"}},
		{"ios", "Origin", "https://web.test", Error{403, "invalid_client"}},
		{"web", "Authorization", "Bearer other", Error{403, "invalid_client"}},
		{"web", "Origin", "https://another.test", Error{403, "invalid_origin"}},
		{"web", "X-CSRF-Protection", "", Error{403, "invalid_csrf"}},
		{"web", "X-Session-Id", "", Error{400, "session_id_required"}},
	} {
		r := request(tc.client)
		if tc.value == "" {
			r.Header.Del(tc.header)
		} else {
			r.Header.Add(tc.header, tc.value)
		}
		if _, e := s.Auth(r); e == nil || *e != tc.want {
			t.Fatalf("%s %s: %v", tc.client, tc.header, e)
		}
	}
}

func TestAuthRejectsMalformedResolution(t *testing.T) {
	s := Service{RPC: testClient(t, "session")}
	for _, body := range []string{
		strings.Replace(verified, sid, account, 1),
		strings.Replace(verified, account, uuid.Nil.String(), 1),
		strings.Replace(verified, "ios", "web", 1),
		strings.Replace(verified, "null", `"2026-02-01T00:00:00Z"`, 1),
		strings.Replace(verified, `,"revoked_at":null`, "", 1),
		strings.Replace(verified, `"generation":2,`, "", 1),
		strings.Replace(verified, `"2099-01-01T00:00:00Z"`, "null", 1),
		"null",
	} {
		s.RPC.http.Transport = transport(func(*http.Request) *http.Response { return reply(200, body) })
		if actor, e := s.Auth(request("ios")); actor != (Actor{}) || e == nil || *e != *Unavailable() {
			t.Fatal("accepted inconsistent session")
		}
	}
	s.RPC.http.Transport = transport(func(*http.Request) *http.Response { return reply(200, "null") })
	ok, err := s.Allowed(t.Context(), uuid.MustParse(account), uuid.MustParse(sid), "ios", nil)
	if ok || err == nil || *Public(err) != *Unavailable() {
		t.Fatal("null live check should be unavailable")
	}
}

func TestPostRoutingAndRetryBoundary(t *testing.T) {
	c := testClient(t, "session")
	for _, tc := range []struct {
		path, host string
		retry      bool
	}{
		{"push/session", "identity", true},
		{"push/inactive", "identity", true},
		{"push/security", "identity", true},
		{"push/message", "chat", true},
		{"push/membership", "chat", true},
		{"calls/activity-verify", "calls", false},
		{"calls/group-verify", "calls", false},
		{"calls/web-push-claim", "calls", false},
	} {
		t.Run(tc.path, func(t *testing.T) {
			key := c.internalKey
			if tc.host == "calls" {
				key = c.webCallKey
			}
			path := "/internal/" + tc.path
			n := 0
			c.http.Transport = transport(func(r *http.Request) *http.Response {
				n++
				checkRPC(t, r, "https://"+tc.host+".test"+path, key)
				if n == 1 {
					return reply(503, "")
				}
				return reply(200, "true")
			})
			var ok bool
			err := c.Post(t.Context(), path, struct{}{}, &ok)
			if tc.retry {
				if err != nil || !ok || n != 2 {
					t.Fatal("expected one retry")
				}
			} else if err == nil || ok || n != 1 {
				t.Fatal("unexpected Calls retry")
			}
		})
	}
}

func TestRPCErrorPolicy(t *testing.T) {
	c := testClient(t, "session")
	for _, tc := range []struct {
		status int
		body   string
		want   Error
	}{
		{401, `{"code":"invalid_session","detail":"private"}`, Error{401, "invalid_session"}},
		{403, `{"code":"not a code"}`, *Unavailable()},
		{429, `{"code":"private"}`, *Unavailable()},
		{200, "bad JSON", *Unavailable()},
		{200, "true" + strings.Repeat(" ", 128<<10), *Unavailable()},
		{302, "", *Unavailable()},
		{307, "", *Unavailable()},
	} {
		c.http.Transport = transport(func(r *http.Request) *http.Response {
			if r.URL.Host != "session.test" {
				t.Fatal("followed a private RPC redirect")
			}
			resp := reply(tc.status, tc.body)
			resp.Header.Set("Location", "https://elsewhere.test/redirect")
			return resp
		})
		var dest bool
		if err := c.Post(t.Context(), "/internal/resolve", struct{}{}, &dest); err == nil || *Public(err) != tc.want {
			t.Errorf("wrong error for %d", tc.status)
		}
	}
	c.http.Transport = transport(func(*http.Request) *http.Response { t.Fatal("unknown RPC requested"); return nil })
	if c.Post(t.Context(), "/internal/unknown", nil, nil) == nil {
		t.Fatal("accepted unknown RPC")
	}
}

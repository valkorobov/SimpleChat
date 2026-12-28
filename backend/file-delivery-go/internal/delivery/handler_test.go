package delivery

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

const (
	origin     = "https://simplechat.test"
	sessionID  = "17a91896-4084-4a2d-b33e-3c11c1e3cc29"
	actorID    = "c50acbca-a83b-4683-81d0-ad704cf3941e"
	objectID   = "f2c976b2-6720-4bfc-b208-2defcbcce133"
	attachment = "/v1/messages/" + objectID + "/attachment"
	chatAvatar = "/v1/chats/" + objectID + "/avatar"
	userAvatar = "/v1/profiles/" + objectID + "/avatar"
	playback   = attachment + "?playback_session=" + sessionID
)

type services struct {
	sessions                     []SessionRequest
	files                        []FileRequest
	sessionErr, fileErr, openErr error
	file                         File
	body                         io.ReadCloser
	length                       int64
	opened                       []string
	interval                     *ByteRange
	failures                     []string
}

func (s *services) ResolveSession(_ context.Context, req SessionRequest) (string, error) {
	s.sessions = append(s.sessions, req)
	return actorID, s.sessionErr
}

func (s *services) ResolveFile(_ context.Context, req FileRequest) (File, error) {
	s.files = append(s.files, req)
	return s.file, s.fileErr
}

func (s *services) Open(_ context.Context, key string, interval *ByteRange) (Stream, error) {
	s.opened = append(s.opened, key)
	s.interval = interval
	return Stream{s.body, s.length}, s.openErr
}

func (s *services) serve(w http.ResponseWriter, r *http.Request) {
	New(origin, s, s, func(_ context.Context, event string) {
		s.failures = append(s.failures, event)
	}).ServeHTTP(w, r)
}

func (s *services) get(t *testing.T, r *http.Request, status int, body string) *httptest.ResponseRecorder {
	t.Helper()
	w := httptest.NewRecorder()
	s.serve(w, r)
	if w.Code != status || w.Body.String() != body {
		t.Fatalf("got %d %q, want %d %q", w.Code, w.Body.String(), status, body)
	}
	if w.Header().Get("Cache-Control") != "no-store" || w.Header().Get("X-Content-Type-Options") != "nosniff" {
		t.Fatalf("missing private response headers: %v", w.Header())
	}
	return w
}

func request(path, client string) *http.Request {
	r := httptest.NewRequest(http.MethodGet, path, nil)
	if client == "" {
		return r
	}
	if client == "playback" {
		r.Header.Set("Sec-Fetch-Site", "same-origin")
		r.Header.Set("Sec-Fetch-Dest", "video")
	} else {
		r.Header.Set("X-SimpleChat-Client", client)
		r.Header.Set("X-Session-Id", sessionID)
	}
	if client == "ios" {
		r.Header.Set("Authorization", "Bearer native-token")
	} else {
		r.Header.Set("Cookie", accessCookie+"=browser-token")
	}
	return r
}

func TestRouteAndSession(t *testing.T) {
	for _, test := range []struct {
		path, client, target string
		preview, activity    bool
	}{
		{attachment, "ios", "message", false, false},
		{attachment + "?variant=content", "web", "message", false, false},
		{attachment + "?variant=content&variant=preview", "ios", "message", true, false},
		{playback, "playback", "message", false, false},
		{chatAvatar + "?variant=preview", "web", "chat", false, true},
		{userAvatar, "ios", "account", false, true},
	} {
		t.Run(test.path+" "+test.client, func(t *testing.T) {
			r := request(test.path, test.client)
			r.RemoteAddr = "[fe80::a%en0]:1234"
			r.Header.Set("X-Forwarded-For", "192.0.2.5")
			r.Header.Set("X-User-Activity", "1")
			wantClient, token := test.client, "native-token"
			if test.client != "ios" {
				wantClient, token = "web", "browser-token"
				r.Header.Set("Origin", origin)
			}
			s := services{fileErr: &Error{"not_found", 404}}
			s.get(t, r, 404, `{"code":"not_found"}`)
			if len(s.sessions) != 1 || len(s.files) != 1 || len(s.opened) != 0 {
				t.Fatal("wrong number of dependency calls")
			}
			session := s.sessions[0]
			if session.IP == nil || *session.IP != "fe80::a" || session.AccessToken != token ||
				session.Client != wantClient || session.ExpectedID != sessionID || session.Activity != test.activity {
				t.Fatal("wrong session resolution")
			}
			if s.files[0] != (FileRequest{actorID, test.target, objectID, test.preview}) {
				t.Fatalf("wrong file request %+v", s.files[0])
			}
			if strings.Contains(r.Pattern, objectID) || !strings.Contains(r.Pattern, "{") {
				t.Fatalf("bad route template %q", r.Pattern)
			}
		})
	}
}

func TestRejectInvalidCredentialsBeforeRPC(t *testing.T) {
	// Duplicate session IDs are handled differently by make_current and make_viewer.
	for _, test := range []struct {
		path, client, action, field, value string
		status                             int
		code                               string
	}{
		{chatAvatar, "", "", "", "", 422, "invalid_request"},
		{attachment, "", "", "", "", 400, "session_id_required"},
		{userAvatar, "web", "del", "X-Session-Id", "", 400, "session_id_required"},
		{attachment, "web", "del", "X-Session-Id", "", 400, "session_id_required"},
		{attachment, "web", "set", "X-Session-Id", "bad", 422, "invalid_request"},
		{chatAvatar, "web", "add", "X-Session-Id", sessionID, 401, "invalid_session"},
		{attachment, "web", "add", "X-Session-Id", sessionID, 400, "session_id_required"},
		{attachment, "ios", "add", "X-SimpleChat-Client", "web", 400, "invalid_client"},
		{chatAvatar, "web", "set", "X-SimpleChat-Client", "desktop", 422, "invalid_request"},
		{chatAvatar, "web", "set", "Authorization", "Bearer native-token", 403, "invalid_client"},
		{attachment, "web", "set", "Origin", "https://other.test", 403, "invalid_origin"},
		{userAvatar, "web", "del", "Cookie", "", 401, "invalid_session"},
		{attachment, "web", "set", "Cookie", accessCookie + "=" + strings.Repeat("x", 129), 401, "invalid_session"},
		{attachment, "ios", "add", "Authorization", "Bearer second", 401, "invalid_session"},
		{attachment, "ios", "set", "Authorization", "Basic invalid", 401, "invalid_session"},
		{attachment, "ios", "del", "Authorization", "", 401, "invalid_session"},
		{attachment, "ios", "set", "Sec-Fetch-Site", "", 403, "invalid_client"},
		{attachment, "ios", "set", "Cookie", accessCookie + "=token", 403, "invalid_client"},
		{userAvatar, "ios", "set", "Cookie", refreshCookie + "=token", 403, "invalid_client"},
		{chatAvatar, "ios", "set", "Origin", origin, 403, "invalid_client"},
		{attachment + "?playback_session=", "playback", "", "", "", 422, "invalid_request"},
		{playback, "ios", "", "", "", 403, "invalid_client"},
		{playback, "playback", "set", "Origin", "https://other.test", 403, "invalid_client"},
		{playback, "playback", "del", "Sec-Fetch-Dest", "", 403, "invalid_client"},
		{playback, "playback", "set", "Sec-Fetch-Site", "cross-site", 403, "invalid_client"},
		{playback, "playback", "set", "X-Session-Id", sessionID, 403, "invalid_client"},
		{playback, "playback", "set", "X-SimpleChat-Client", "web", 403, "invalid_client"},
		{playback, "playback", "set", "Authorization", "", 403, "invalid_client"},
		{playback, "playback", "del", "Cookie", "", 401, "invalid_session"},
	} {
		t.Run(test.path+" "+test.field, func(t *testing.T) {
			r := request(test.path, test.client)
			switch test.action {
			case "add":
				r.Header.Add(test.field, test.value)
			case "set":
				r.Header.Set(test.field, test.value)
			case "del":
				r.Header.Del(test.field)
			}
			var s services
			s.get(t, r, test.status, `{"code":"`+test.code+`"}`)
			if len(s.sessions)+len(s.files)+len(s.opened) != 0 {
				t.Fatal("unexpected dependency call")
			}
		})
	}
}

func TestRouter(t *testing.T) {
	var s services
	s.get(t, request("/health", ""), 200, `{"service":"file-delivery"}`)
	for _, path := range []string{"/internal/files/resolve", "/v1/chats//avatar", attachment + "/extra", "/v1/chats/me/messages", "/v1/chats/a%2Fb/avatar"} {
		s.get(t, request(path, ""), 404, `{"detail":"Not Found"}`)
	}
	for _, method := range []string{"HEAD", "POST"} {
		r := request(attachment, "ios")
		r.Method = method
		w := s.get(t, r, 405, `{"detail":"Method Not Allowed"}`)
		if w.Header().Get("Allow") != "GET" {
			t.Fatal("Allow not set")
		}
	}
	if len(s.sessions) != 0 {
		t.Fatal("unexpected session call")
	}
}

func TestObjectValidationAfterSession(t *testing.T) {
	for _, path := range []string{"/v1/chats/bad/avatar", attachment + "?variant=raw", attachment + "?variant=", strings.Replace(attachment, objectID, "x"+objectID+"x", 1)} {
		var s services
		s.get(t, request(path, "ios"), 422, `{"code":"invalid_request"}`)
		if len(s.sessions) != 1 || len(s.files)+len(s.opened) != 0 {
			t.Fatal("wrong validation order")
		}
	}
}

func TestEachRangeChecksSessionAndMembership(t *testing.T) {
	s := services{sessionErr: &Error{"invalid_session", 401}}
	r := request(playback, "playback")
	r.Header.Set("Range", "bytes=1-3")
	s.get(t, r, 401, `{"code":"invalid_session"}`)
	s.sessionErr = nil
	s.fileErr = &Error{"not_found", 404}
	s.get(t, r, 404, `{"code":"not_found"}`)
	s.fileErr = errors.New("internal details")
	s.get(t, r, 503, `{"code":"service_unavailable"}`)
	if len(s.sessions) != 3 || len(s.files) != 2 || len(s.opened) != 0 {
		t.Fatal("authorization not enforced")
	}
}

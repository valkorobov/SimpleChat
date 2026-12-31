package core

import (
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestDecodeStrictObject(t *testing.T) {
	const body = `{"id":"ok"}`
	limit := body + strings.Repeat(" ", (64<<10)-len(body))
	for _, tc := range []struct {
		name, content, data string
		accept              bool
	}{
		{"default", "", body, true},
		{"parameters", "application/json; charset=utf-8", "\n" + body + "\t", true},
		{"vendor", "application/vnd.simplechat+json", body, true},
		{"wrong-media-type", "text/plain", body, false},
		{"bad-parameter", "application/json; =", body, false},
		{"array", "", "[" + body + "]", false},
		{"null", "", "null", false},
		{"empty", "", " \n", false},
		{"trailing", "", body + body, false},
		{"unknown", "", `{"id":"ok","extra":false}`, false},
		{"case", "", `{"ID":"ok"}`, false},
		{"duplicate", "", `{"id":"one","id":"two"}`, false},
		{"boundary", "", limit, true},
		{"too-large", "", limit + " ", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := httptest.NewRequest("PUT", "/", strings.NewReader(tc.data))
			r.Header.Set("Content-Type", tc.content)
			var dest struct {
				ID string `json:"id"`
			}
			if err := Decode(r, &dest); (err == nil) != tc.accept || (tc.accept && dest.ID != "ok") {
				t.Fatalf("unexpected decoding result: %v", err)
			}
		})
	}
}

func TestRouteCredentialsAndMethods(t *testing.T) {
	c := testClient(t, "identity")
	mux := http.NewServeMux()
	for _, pattern := range []string{"POST /internal/voip/ring", "POST /internal/web-push/ring", "POST /internal/calls/group-invite", "GET /v1/notifications/web"} {
		Handle(mux, pattern, func(w http.ResponseWriter, _ *http.Request) *Error {
			Write(w, 204, "unused")
			return nil
		})
	}
	Handle(mux, "PUT /v1/notifications/device", func(http.ResponseWriter, *http.Request) *Error { return Invalid() })
	handler := (&Service{RPC: c}).Handler(mux)
	for _, tc := range []struct {
		method, path string
		tokens       []string
		want         int
	}{
		{"GET", "/health", nil, 200},
		{"GET", "/v1/notifications/web", nil, 204},
		{"HEAD", "/v1/notifications/web", nil, 405},
		{"POST", "/v1/notifications/web", nil, 405},
		{"PUT", "/v1/notifications/device", nil, 422},
		{"GET", "/missing", nil, 404},
		{"POST", "/internal/voip/ring", nil, 403},
		{"POST", "/internal/voip/ring", []string{c.webCallKey}, 403},
		{"POST", "/internal/voip/ring", []string{c.voipKey, c.voipKey}, 403},
		{"POST", "/internal/voip/ring", []string{c.voipKey}, 204},
		{"POST", "/%69nternal/%76oip/ring", nil, 403},
		{"POST", "/%69nternal/%76oip/ring", []string{c.voipKey}, 204},
		{"POST", "/internal/web-push/ring", []string{c.voipKey}, 403},
		{"POST", "/internal/web-push/ring", []string{c.webCallKey}, 204},
		{"POST", "/internal/calls/group-invite", []string{c.internalKey}, 403},
		{"POST", "/internal/calls/group-invite", []string{c.webCallKey}, 204},
	} {
		r := httptest.NewRequest(tc.method, tc.path, nil)
		for _, value := range tc.tokens {
			r.Header.Add("X-Internal-Token", value)
		}
		w := httptest.NewRecorder()
		handler.ServeHTTP(w, r)
		if w.Code != tc.want || w.Header().Get("Cache-Control") != "no-store" || w.Header().Get("X-Content-Type-Options") != "nosniff" {
			t.Fatalf("%s %s: unexpected status %d or missing response protections", tc.method, tc.path, w.Code)
		}
		if want, ok := map[int]string{200: `{"service":"notifications"}`, 204: "", 403: `{"code":"forbidden"}`, 422: `{"code":"invalid_request"}`}[tc.want]; ok && w.Body.String() != want {
			t.Errorf("%s %s: unexpected response body", tc.method, tc.path)
		}
	}
}

func TestOnlyPublicErrorsReachClient(t *testing.T) {
	typed := Fail(401, "invalid_session")
	if Public(fmt.Errorf("upstream: %w", typed)) != typed || typed.Error() != "invalid_session" {
		t.Fatal("lost public error")
	}
	if *Public(errors.New("private upstream failure")) != *Unavailable() {
		t.Fatal("unsafe error")
	}
	w := httptest.NewRecorder()
	Write(w, 200, make(chan int))
	if w.Code != 503 || w.Body.String() != `{"code":"service_unavailable"}` || w.Header().Get("Content-Type") != "application/json" {
		t.Fatal("marshalling failure should return a generic JSON error")
	}
}

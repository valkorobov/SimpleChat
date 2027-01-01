package delivery

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestTranscriptionAuthorizationAndStreaming(t *testing.T) {
	const (
		path = "/internal/transcription/audio"
		key  = "worker-token-only-for-resolving-voices"
		job  = `{"job_id":"` + objectID + `","lease":"` + sessionID + `"}`
	)
	request := func(data string) *http.Request {
		req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(data))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("X-Internal-Token", key)
		return req
	}
	s := &services{length: 5, body: io.NopCloser(strings.NewReader("voice"))}
	h := New(origin, s, s, nil)
	check := func(r *http.Request, code int) *httptest.ResponseRecorder {
		t.Helper()
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		if w.Code != code || strings.Contains(w.Body.String(), sessionID) {
			t.Fatalf("unexpected status or lease exposure: %d", w.Code)
		}
		return w
	}
	check(request(job), 404)
	var authorized bool
	resolutions := 0
	h.EnableTranscription(key, func(_ context.Context, req VoiceLease) (File, error) {
		resolutions++
		if req.JobID != objectID || req.Lease != sessionID {
			t.Fatal("unexpected lease")
		}
		if !authorized {
			return File{}, &Error{"not_found", 404}
		}
		return File{Key: "objects/" + objectID + "/content", Kind: "voice", MIME: "audio/mp4", Size: 5}, nil
	})
	req := request(job)
	req.Header.Del("X-Internal-Token")
	check(req, 403)
	req.Header.Set("X-Internal-Token", "chat-token")
	check(req, 403)
	req.Header.Add("X-Internal-Token", key)
	check(req, 403)
	req = request(job)
	req.Method = "GET"
	check(req, 405)
	req = request(job)
	req.Header.Add("Range", "bytes=0-0")
	check(req, 422)
	req = request(job)
	req.URL.RawQuery = "preview=true"
	check(req, 422)
	for _, data := range []string{"", "{}", job + job, strings.Repeat(" ", 513) + job,
		strings.Replace(job, objectID, "1", 1), strings.Replace(job, sessionID, "", 1),
		strings.Replace(job, "}", `,"key":"incoming/file"}`, 1),
	} {
		check(request(data), 422)
	}
	if resolutions > 0 {
		t.Fatal("invalid request reached Chat")
	}
	check(request(job), 404)
	if len(s.opened) != 0 {
		t.Fatal("revoked lease opened storage")
	}
	authorized = true
	w := check(request(job), 200)
	if resolutions != 2 || len(s.opened) != 1 || len(s.sessions)+len(s.files) != 0 || s.interval != nil ||
		w.Body.String() != "voice" || w.Header().Get("Content-Type") != "audio/mp4" ||
		w.Header().Get("Content-Length") != "5" || w.Header().Get("Cache-Control") != "no-store" {
		t.Fatal("expected exactly one authorized, full M4A response")
	}
	s.length = 7
	s.body = io.NopCloser(strings.NewReader("changed"))
	check(request(job), 503)
}

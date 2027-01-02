package server

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"github.com/google/uuid"
)

func TestCallsHealthAndEligibility(t *testing.T) {
	t.Setenv("SIMPLECHAT_CALLS", "0")
	if callPilot() != nil {
		t.Fatal("disabled pilot")
	}
	audio, video, other := uuid.New(), uuid.New(), uuid.New()
	t.Setenv("SIMPLECHAT_CALLS", "1")
	t.Setenv("SIMPLECHAT_VIDEO_CALLS", "1")
	t.Setenv("SIMPLECHAT_CALLS_ACCOUNTS", audio.String()+", "+video.String())
	t.Setenv("SIMPLECHAT_VIDEO_CALLS_ACCOUNTS", video.String())
	var body atomic.Value
	body.Store(`{"service":"calls","audio":true,"video":true}`)
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" || r.URL.Path != "/health" || r.Header.Get("Authorization")+r.Header.Get("X-Internal-Token")+r.Header.Get("Cookie") != "" {
			t.Error("Unexpected health request")
		}
		fmt.Fprint(w, body.Load())
	}))
	defer s.Close()
	t.Setenv("SIMPLECHAT_CALLS_URL", s.URL)
	c := callPilot()
	client := newHTTP(1, 1, time.Second)
	defer client.CloseIdleConnections()
	if a, v := c.allowed(video, time.Now()); a || v {
		t.Fatal("unconfirmed health")
	}
	if !c.refresh(t.Context(), client) {
		t.Fatal("missing health")
	}
	current := c.state.Load()
	if delta := time.Until(current.until); delta > 15*time.Second || delta < 14*time.Second {
		t.Fatal(delta)
	}
	if a, v := c.allowed(audio, time.Now()); !a || v {
		t.Fatal("audio-only user")
	}
	if a, v := c.allowed(other, time.Now()); a || v {
		t.Fatal("private pilot")
	}
	if a, v := c.allowed(video, time.Now()); !a || !v {
		t.Fatal("video user")
	}
	for _, bad := range []string{`{"service":"other","audio":true,"video":true}`, `{"service":"calls","audio":true}`,
		`{"service":"calls","audio":true,"video":true,"extra":false}`, `not JSON`} {
		body.Store(bad)
		if c.refresh(t.Context(), client) || current != c.state.Load() {
			t.Fatal("invalid health extended grace")
		}
	}
	if a, v := c.allowed(video, current.until); a || v {
		t.Fatal("stale health")
	}
	body.Store(`{"service":"calls","audio":false,"video":true}`)
	if !c.refresh(t.Context(), client) {
		t.Fatal("failed to refresh disabled snapshot")
	}
	if a, v := c.allowed(video, time.Now()); a || v {
		t.Fatal("video without audio")
	}
	t.Setenv("SIMPLECHAT_VIDEO_CALLS_ACCOUNTS", "bad")
	if pilot := callPilot(); pilot == nil || pilot.video {
		t.Fatal("invalid video list should disable only video")
	}
	t.Setenv("SIMPLECHAT_CALLS_ACCOUNTS", "bad")
	if callPilot() != nil {
		t.Fatal("invalid allowlist")
	}
}

package observe

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"
)

func TestDisabledAndInvalidSampling(t *testing.T) {
	t.Setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "")
	m, err := New(t.Context())
	if err != nil || m != nil {
		t.Fatalf("disabled: %v, %v", m, err)
	}
	m.Retry("chat")
	m.Failure(t.Context(), "file.stream")
	m.Close()
	t.Setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
	for _, value := range []string{"-1", "1.5", "NaN", "invalid"} {
		t.Setenv("OTEL_TRACES_SAMPLER_ARG", value)
		if _, err := New(t.Context()); err == nil {
			t.Errorf("accepted %q", value)
		}
	}
}

func TestExportedSignals(t *testing.T) {
	var mu sync.Mutex
	exported := make(map[string]string)
	collector := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, err := io.ReadAll(r.Body)
		if err != nil {
			t.Error(err)
		}
		mu.Lock()
		exported[r.URL.Path] += string(body)
		mu.Unlock()
		w.Header().Set("Content-Type", "application/x-protobuf")
		w.WriteHeader(200)
	}))
	defer collector.Close()
	t.Setenv("OTEL_EXPORTER_OTLP_ENDPOINT", collector.URL)
	t.Setenv("OTEL_TRACES_SAMPLER_ARG", "1")
	m, err := New(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	handler := m.Wrap(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/health" {
			return
		}
		r.Pattern = "/v1/messages/{message_id}/attachment"
		m.Retry("chat")
		m.Failure(r.Context(), "file.open")
		w.WriteHeader(503)
	}))
	rec := httptest.NewRecorder()
	req := httptest.NewRequest("GET", "/v1/messages/private-uuid/attachment?playback_session=private-session", nil)
	req.Header.Set("Authorization", "Bearer private-auth")
	req.Header.Set("Cookie", "private-cookie")
	handler.ServeHTTP(rec, req)
	if rec.Code != 503 || len(rec.Header().Get("X-Trace-Id")) != 32 {
		t.Fatal("missing error response or trace ID")
	}
	health := httptest.NewRecorder()
	handler.ServeHTTP(health, httptest.NewRequest("GET", "/health", nil))
	if health.Header().Get("X-Trace-Id") != "" {
		t.Error("traced health probe")
	}
	m.Failure(t.Context(), "http.identity")
	m.Failure(t.Context(), "private-object-key")
	cancelled, cancel := context.WithCancel(t.Context())
	cancel()
	m.Failure(cancelled, "file.stream")
	expired, stop := context.WithTimeout(t.Context(), -time.Second)
	defer stop()
	m.Failure(expired, "http.chat")
	if err := m.meters.ForceFlush(t.Context()); err != nil {
		t.Fatal(err)
	}
	m.Close()
	mu.Lock()
	defer mu.Unlock()
	for path, attrs := range map[string][]string{
		"/v1/metrics": {"simplechat.http.duration", "simplechat.service.up", "simplechat.retries", "simplechat.failures"},
		"/v1/traces":  {"GET /v1/messages/{message_id}/attachment", "http.response.status_code"},
		"/v1/logs":    {"service.started", "service.stopped", "http.request", "operation.failed", "INFO", "ERROR"},
	} {
		body := exported[path]
		if path == "/v1/logs" || path == "/v1/metrics" {
			attrs = append(attrs, "component", "file.open", "error.type", "OSError", "HTTPError", "CancelledError", "TimeoutError", "RuntimeError")
		}
		for _, attr := range append(attrs, "file-delivery") {
			if !strings.Contains(body, attr) {
				t.Errorf("%s missing %s", path, attr)
			}
		}
		if strings.Contains(body, "private-") || strings.Contains(body, "/health") {
			t.Errorf("sensitive data in %s", path)
		}
	}
}

package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"simplechat/chat-read/probe"
)

func TestDiagnosticsCorrelateOnlyRequestedReads(t *testing.T) {
	t.Setenv("SIMPLECHAT_INBOX_DIAGNOSTICS", "1")
	s := &Server{inboxKey: key, diagnostics: probe.New()}
	mux := s.Handler()
	ids := []string{strings.Repeat("a", 32), strings.Repeat("b", 32), strings.Repeat("c", 32)}
	for i, route := range []string{"/internal/inbox/snapshot", "/internal/inbox/snapshot-v2", path} {
		method := "POST"
		if route == path {
			method = "GET"
		}
		req := httptest.NewRequest(method, route, strings.NewReader("{}"))
		req.Header.Set("X-Internal-Token", key)
		req.Header.Set("X-Load-Trace", ids[i])
		w := httptest.NewRecorder()
		mux.ServeHTTP(w, req)
		if w.Code != 422 || w.Header().Get("X-Load-Trace") != "" {
			t.Fatalf("unexpected public response for %s", route)
		}
	}
	rec := httptest.NewRecorder()
	mux.ServeHTTP(rec, httptest.NewRequest("GET", "/internal/diagnostics", nil))
	var records map[string]map[string]int64
	if json.Unmarshal(rec.Body.Bytes(), &records) != nil || len(records) != len(ids) || strings.Contains(rec.Body.String(), key) {
		t.Fatal("invalid diagnostics response")
	}
	for i, trace := range ids {
		values := records[trace]
		if values["status"] != 422 || values["response_bytes"] == 0 {
			t.Fatal("missing response metrics")
		}
		for _, stage := range []string{"total", "encode", "write"} {
			if _, ok := values[stage]; !ok {
				t.Fatal("missing", stage)
			}
		}
		if _, ok := values["decode"]; ok != (i < 2) {
			t.Fatal("unexpected snapshot measurement")
		}
	}
}

func TestLoadTraceOnlyReachesSessionResolver(t *testing.T) {
	const trace = "00112233445566778899aabbccddeeff"
	t.Setenv("SIMPLECHAT_INBOX_DIAGNOSTICS", "1")
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		got := r.Header.Get("X-Load-Trace")
		if r.URL.Path == "/internal/resolve" && got != trace || r.URL.Path != "/internal/resolve" && got != "" {
			t.Error("unexpected diagnostic header")
		}
		w.Write([]byte("{}"))
	}))
	defer upstream.Close()
	resolver, err := NewResolver(upstream.URL, key, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer resolver.Close()
	ctx := probe.WithTrace(t.Context(), trace)
	if _, _, err := resolver.attempt(ctx, resolver.identity, nil); err != nil {
		t.Fatal(err)
	}
	if _, err := resolver.ProfileSnapshot(ctx, key, []string{id}); err != nil {
		t.Fatal(err)
	}
}

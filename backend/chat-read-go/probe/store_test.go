package probe

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
)

func snapshot(t *testing.T, s *Store) map[string]map[string]int64 {
	t.Helper()
	mux := http.NewServeMux()
	s.Register(mux)
	w := httptest.NewRecorder()
	mux.ServeHTTP(w, httptest.NewRequest("GET", "/internal/diagnostics", nil))
	if s == nil {
		if w.Code != http.StatusNotFound {
			t.Fatal("disabled probe must not expose a route")
		}
		return nil
	}
	var result map[string]map[string]int64
	if w.Code != 200 || w.Header().Get("Cache-Control") != "no-store" || json.Unmarshal(w.Body.Bytes(), &result) != nil {
		t.Fatal("invalid diagnostics snapshot")
	}
	return result
}

func TestOptInAndTraceValidation(t *testing.T) {
	const id = "0123456789abcdef0123456789abcdef"
	t.Setenv("SIMPLECHAT_INBOX_DIAGNOSTICS", "0")
	r := httptest.NewRequest("GET", "/", nil)
	r.Header.Set("X-Load-Trace", id)
	if s := New(); s != nil || s.Trace(r) != "" {
		t.Fatal("unexpected diagnostics")
	}
	snapshot(t, New())
	t.Setenv("SIMPLECHAT_INBOX_DIAGNOSTICS", "1")
	s := New()
	if s.Trace(r) != id || TraceID(WithTrace(r.Context(), id)) != id {
		t.Fatal("trace lost")
	}
	r.Header.Add("X-Load-Trace", id)
	if s.Trace(r) != "" {
		t.Fatal("ambiguous trace")
	}
	for _, invalid := range []string{"", id[:31], id + "a", strings.ToUpper(id), "z" + id[1:], "token"} {
		r.Header.Set("X-Load-Trace", invalid)
		if s.Trace(r) != "" || TraceID(WithTrace(r.Context(), invalid)) != "" {
			t.Fatal("invalid trace accepted")
		}
		s.Put(invalid, map[string]int64{"total": 1})
	}
	if len(snapshot(t, s)) != 0 {
		t.Fatal("invalid ID stored")
	}
}

func TestBoundedConcurrentSnapshots(t *testing.T) {
	t.Setenv("SIMPLECHAT_INBOX_DIAGNOSTICS", "1")
	s := New()
	id := func(n int) string { return fmt.Sprintf("%032x", n) }
	var wg sync.WaitGroup
	wg.Go(func() {
		for i := 0; i <= capacity; i++ {
			s.Put(id(i), map[string]int64{"total": int64(i)})
		}
	})
	snapshot(t, s)
	wg.Wait()
	values := map[string]int64{"total": -1}
	s.Put(id(1), values)
	values["total"] = 0
	for range 2 {
		records := snapshot(t, s)
		if len(records) != capacity || records[id(0)] != nil || records[id(1)]["total"] != -1 {
			t.Fatal("expected an immutable bounded snapshot, including the latest retry")
		}
	}
}

func TestAddAccumulatesConcurrentRetries(t *testing.T) {
	t.Setenv("SIMPLECHAT_INBOX_DIAGNOSTICS", "1")
	s := New()
	const id = "0123456789abcdef0123456789abcdef"
	values := map[string]int64{"total": 42, "attempts": 1}
	var wg sync.WaitGroup
	for range 10 {
		wg.Go(func() { s.Add(id, values) })
	}
	snapshot(t, s)
	wg.Wait()
	values["total"] = 0
	record := snapshot(t, s)[id]
	if record["total"] != 420 || record["attempts"] != 10 {
		t.Fatal("RPC retry totals lost")
	}
}

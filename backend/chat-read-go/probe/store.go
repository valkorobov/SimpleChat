// Package probe joins disposable load measurements by an opaque, random ID.
// It exports no request payloads, paths, database statements or credentials.
package probe

import (
	"context"
	"encoding/json"
	"maps"
	"net/http"
	"os"
	"regexp"
	"sync"
)

const capacity = 2048

var validID = regexp.MustCompile(`^[a-f0-9]{32}$`)

type Store struct {
	mu      sync.Mutex
	records map[string]map[string]int64
	keys    [capacity]string
	next    int
}

func New() *Store {
	if os.Getenv("SIMPLECHAT_INBOX_DIAGNOSTICS") != "1" {
		return nil
	}
	return &Store{records: make(map[string]map[string]int64)}
}

func (s *Store) Trace(r *http.Request) string {
	if s != nil {
		if ids := r.Header.Values("X-Load-Trace"); len(ids) == 1 && validID.MatchString(ids[0]) {
			return ids[0]
		}
	}
	return ""
}

type traceKey struct{}

func WithTrace(ctx context.Context, id string) context.Context {
	if !validID.MatchString(id) {
		return ctx
	}
	return context.WithValue(ctx, traceKey{}, id)
}

func TraceID(ctx context.Context) string {
	id, _ := ctx.Value(traceKey{}).(string)
	return id
}

// Put replaces a retried call's measurements without using a second slot.
// The keys of values must be fixed operation names. Durations are microseconds.
func (s *Store) Put(id string, values map[string]int64) {
	s.store(id, values, false)
}

// Add accumulates attempts of a retried RPC under the same trace. Publish
// a fresh map every time so snapshots already being encoded stay immutable.
func (s *Store) Add(id string, values map[string]int64) {
	if len(values) != 0 {
		s.store(id, values, true)
	}
}

func (s *Store) store(id string, values map[string]int64, add bool) {
	if s == nil || !validID.MatchString(id) {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	next := maps.Clone(values)
	if previous, exists := s.records[id]; !exists {
		delete(s.records, s.keys[s.next])
		s.keys[s.next] = id
		s.next = (s.next + 1) % capacity
	} else if add {
		for key, value := range previous {
			next[key] += value
		}
	}
	s.records[id] = next
}

// Register exposes a bounded snapshot on the internal service network only.
// The generator reads it between windows, without clearing in-flight traces.
func (s *Store) Register(mux *http.ServeMux) {
	if s == nil {
		return
	}
	mux.HandleFunc("GET /internal/diagnostics", func(w http.ResponseWriter, _ *http.Request) {
		s.mu.Lock()
		snapshot := maps.Clone(s.records)
		s.mu.Unlock()
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(snapshot)
	})
}

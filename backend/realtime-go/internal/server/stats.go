package server

import (
	"context"
	"crypto/subtle"
	"encoding/json"
	"net/http"
	"runtime"
	"strings"
	"sync/atomic"
	"time"

	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/metric"
)

// The opt-in load harness reads deltas of process totals. Labels, identifiers,
// arguments and ticket contents must never enter this endpoint.
type stats map[string]*atomic.Int64

func counters() stats {
	s := stats{}
	for _, k := range strings.Fields(`
 active_checks active active_ids active_results active_retries active_failures active_batch_us active_rpc_us active_pool_us
 readers_checks readers readers_results readers_retries readers_failures readers_batch_us readers_rpc_us readers_pool_us
 consume consume_results consume_failures consume_rpc_us consume_pool_us
 opened closed lost ping pong enqueued merged dequeued sent overflow queue_max queue_us close_1008 close_1013
 presence_connect presence_renew presence_disconnect presence_failed presence_requested presence_renewed`) {
		s[k] = &atomic.Int64{}
	}
	return s
}

func (s stats) add(name string, n int64) {
	if s != nil {
		s[name].Add(n)
	}
}

func (s stats) observedDepth(n int64) {
	if s == nil {
		return
	}
	peak := s["queue_max"]
	for old := peak.Load(); old < n; old = peak.Load() {
		if peak.CompareAndSwap(old, n) {
			return
		}
	}
}

func (s stats) serve(token string) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		keys := r.Header.Values("X-Internal-Token")
		if len(keys) != 1 || subtle.ConstantTimeCompare([]byte(keys[0]), []byte(token)) != 1 {
			w.WriteHeader(http.StatusForbidden)
			return
		}
		result := make(map[string]int64, len(s)+1)
		result["goroutines"] = int64(runtime.NumGoroutine())
		for key, val := range s {
			result[key] = val.Load()
		}
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Cache-Control", "private, no-store")
		json.NewEncoder(w).Encode(result)
	}
}

type metrics struct {
	up           metric.Int64Gauge
	sockets      metric.Int64UpDownCounter
	sent, typing metric.Int64Counter
	typingCheck  metric.Float64Histogram
}

func instruments() metrics {
	m := otel.Meter("simplechat")
	up, _ := m.Int64Gauge("simplechat.service.up")
	sockets, _ := m.Int64UpDownCounter("simplechat.websockets")
	sent, _ := m.Int64Counter("simplechat.websocket.sent")
	typing, _ := m.Int64Counter("simplechat.typing")
	typingCheck, _ := m.Float64Histogram("simplechat.typing.check", metric.WithUnit("s"))
	return metrics{up, sockets, sent, typing, typingCheck}
}

func (m metrics) typingEvent(result string) {
	m.typing.Add(context.Background(), 1, metric.WithAttributes(attribute.String("result", result)))
}

func elapsed(t time.Time) int64 { return time.Since(t).Microseconds() }

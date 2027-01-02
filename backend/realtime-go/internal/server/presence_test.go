package server

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/google/uuid"
)

type stalledPresence struct {
	calls   atomic.Int32
	release chan struct{}
}

func (s *stalledPresence) RoundTrip(req *http.Request) (*http.Response, error) {
	defer req.Body.Close()
	s.calls.Add(1)
	select {
	case <-s.release:
		return &http.Response{StatusCode: http.StatusOK, Body: io.NopCloser(strings.NewReader("true"))}, nil
	case <-req.Context().Done():
		return nil, req.Context().Err()
	}
}

func TestStalledPresenceQueueIsBounded(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRPC(Config{presence: target{"presence", "http://presence", "pulse"}}, nil, instruments())
		defer r.close()
		pool := &stalledPresence{release: make(chan struct{})}
		r.pulses.Transport = pool
		account := uuid.New()
		for range 512 {
			go r.connect(t.Context(), account, uuid.New())
		}
		synctest.Wait()
		overflow := r.connect(t.Context(), account, uuid.New())
		close(pool.release)
		synctest.Wait()
		if overflow || pool.calls.Load() != 512 {
			t.Fatal("presence queue failed to enforce its limit", pool.calls.Load())
		}
		if !r.connect(t.Context(), account, uuid.New()) {
			t.Fatal("presence queue failed to recover")
		}
	})
}

func TestLeaseRenewalWaitsForFreshPongAndDisconnectFollowsWrite(t *testing.T) {
	var connects atomic.Int32
	var renewed atomic.Bool
	var closed atomic.Bool
	account := uuid.New()
	entered, release := make(chan struct{}), make(chan struct{})
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Internal-Token") != "pulse" {
			t.Error("wrong presence credential")
		}
		switch r.URL.Path {
		case "/internal/presence/connect":
			var in struct {
				Account uuid.UUID `json:"account_id"`
				At      time.Time `json:"confirmed_at"`
			}
			if json.NewDecoder(r.Body).Decode(&in) != nil || in.Account != account || in.At.IsZero() {
				t.Error("bad connect")
			}
			json.NewEncoder(w).Encode(connects.Add(1) > 1)
		case "/internal/presence/renew":
			var in activeRequest
			if json.NewDecoder(r.Body).Decode(&in) != nil || len(in.IDs) != 1 {
				t.Error("bad renew")
			}
			close(entered)
			select {
			case <-r.Context().Done():
				return
			case <-release:
			}
			renewed.Store(true)
			json.NewEncoder(w).Encode(append(in.IDs, uuid.New()))
		case "/internal/presence/disconnect":
			var body struct {
				Lost bool `json:"lost"`
			}
			if !renewed.Load() || json.NewDecoder(r.Body).Decode(&body) != nil || !body.Lost {
				t.Error("disconnect raced renewal or missed lost socket")
			}
			closed.Store(true)
			w.WriteHeader(204)
		}
	}))
	defer srv.Close()
	r := newRPC(Config{presence: target{"presence", srv.URL, "pulse"}, stats: counters()}, nil, instruments())
	defer r.close()
	h := &heartbeat{rpc: r}
	h.open(t.Context(), account)
	if h.registered || h.pong() {
		t.Fatal("unconfirmed presence")
	}
	first := h.next
	tick := func(at time.Time, want bool) {
		t.Helper()
		ping, err := h.due(t.Context(), at)
		if err != nil || ping != want {
			t.Fatal(ping, err)
		}
	}
	tick(first.Add(-time.Millisecond), false)
	tick(first, true)
	if connects.Load() != 1 || !h.pong() || h.pong() {
		t.Fatal("unexpected registration or duplicate pong")
	}
	tick(first.Add(time.Second), false)
	<-h.pending.done
	tick(first.Add(pingInterval), true)
	if !h.registered || !h.pong() {
		t.Fatal("did not recover from outage")
	}
	tick(first.Add(pingInterval+time.Second), false)
	<-entered
	tick(first.Add(2*pingInterval), true)
	if _, err := h.due(t.Context(), first.Add(3*pingInterval)); err != resync {
		t.Fatal("missed pong without resync")
	}
	done := make(chan struct{})
	go func() { h.close(); close(done) }()
	close(release)
	<-done
	if !closed.Load() || r.stats["presence_renewed"].Load() != 1 || r.stats["presence_requested"].Load() != 1 || r.stats["lost"].Load() != 1 || connects.Load() != 2 {
		t.Fatal("incorrect lease transitions")
	}
}

func TestRenewalSplitsAt500Connections(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		calls := make(chan int, 2)
		b := newBatches(func(_ context.Context, _ uuid.UUID, ids set[uuid.UUID]) (set[uuid.UUID], error) {
			calls <- len(ids)
			return ids, nil
		}, nil, "", 500)
		for range 501 {
			b.submit(t.Context(), uuid.Nil, uuid.New())
		}
		b.work.Wait()
		first, second := <-calls, <-calls
		if min(first, second) != 1 || max(first, second) != 500 {
			t.Fatalf("%d and %d IDs", first, second)
		}
	})
}

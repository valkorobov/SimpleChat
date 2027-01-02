package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/google/uuid"
)

func testAccess(t *testing.T, h http.HandlerFunc) *rpc {
	t.Helper()
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		key := "internal"
		if r.URL.Path == "/internal/realtime/active" {
			key = "session"
		}
		if r.Method != "POST" || !slices.Equal(r.Header.Values("X-Internal-Token"), []string{key}) ||
			r.Header.Get("Content-Type") != "application/json" {
			t.Error("Invalid Realtime RPC request")
		}
		h(w, r)
	}))
	t.Cleanup(s.Close)
	cfg := Config{
		identity: target{"identity", s.URL, "internal"}, session: target{"session", s.URL, "session"},
		chat: target{"chat", s.URL, "internal"}, stats: counters(),
	}
	r := newRPC(cfg, nil, instruments())
	t.Cleanup(r.close)
	return r
}

func TestConsumeNeverRetries(t *testing.T) {
	for _, status := range []int{200, 401, 502, 503, 504, 0} {
		var calls atomic.Int32
		want := grant{uuid.New(), uuid.New(), 4}
		r := testAccess(t, func(w http.ResponseWriter, r *http.Request) {
			var payload map[string]string
			if r.URL.Path != "/internal/realtime/consume" || json.NewDecoder(r.Body).Decode(&payload) != nil ||
				len(payload) != 2 || payload["ticket"] != "test" || payload["client"] != "web" {
				t.Error("Invalid consume")
			}
			calls.Add(1)
			if status == 0 {
				panic(http.ErrAbortHandler)
			} // consumed, response lost
			w.WriteHeader(status)
			json.NewEncoder(w).Encode(want)
		})
		got, err := r.consume(t.Context(), "test", "web")
		if calls.Load() != 1 || (status == 200 && (got != want || err != nil)) || (status == 401 && !errors.Is(err, denied)) ||
			(status != 200 && status != 401 && !errors.Is(err, resync)) {
			t.Fatalf("consume status %d, attempts %d, error %v", status, calls.Load(), err)
		}
	}
}

func TestActiveRequiresExactSessionTuple(t *testing.T) {
	g := grant{uuid.New(), uuid.New(), 2}
	for _, tc := range []struct {
		response string
		active   bool
		err      error
	}{
		{fmt.Sprintf(`[["%s","%s",2]]`, g.Account, g.Session), true, nil},
		{fmt.Sprintf(`[["%s","%s",3]]`, g.Account, g.Session), false, nil},
		{fmt.Sprintf(`[["%s","%s",2]]`, uuid.New(), g.Session), false, nil},
		{"[]", false, nil}, {"null", false, resync}, {"[[]]", false, resync},
		{fmt.Sprintf(`[["%s","%s",2]]`, g.Account, uuid.New()), false, resync},
		{fmt.Sprintf(`[["%s","%s","2"]]`, g.Account, g.Session), false, resync},
		{fmt.Sprintf(`[["%s","%s",2],["%s","%s",1]]`, g.Account, g.Session, g.Account, g.Session), false, resync},
	} {
		r := testAccess(t, func(w http.ResponseWriter, r *http.Request) {
			var ids struct {
				IDs []uuid.UUID `json:"ids"`
			}
			if r.URL.Path != "/internal/realtime/active" || json.NewDecoder(r.Body).Decode(&ids) != nil ||
				!slices.Equal(ids.IDs, []uuid.UUID{g.Session}) {
				t.Error("Request did not deduplicate session IDs")
			}
			fmt.Fprint(w, tc.response)
		})
		newer := g
		newer.Generation++
		rows, err := r.valid(t.Context(), uuid.Nil, set[grant]{g: true, newer: true})
		if rows[g] != tc.active || !errors.Is(err, tc.err) {
			t.Fatal(tc.response, err)
		}
	}
}

func TestReaderRetryBudget(t *testing.T) {
	room, account := uuid.New(), uuid.New()
	for _, status := range []int{0, 401, 500, 502, 503, 504} {
		var calls atomic.Int32
		r := testAccess(t, func(w http.ResponseWriter, r *http.Request) {
			var body map[string]uuid.UUID
			if r.URL.Path != "/internal/realtime/readers" || json.NewDecoder(r.Body).Decode(&body) != nil ||
				len(body) != 1 || body["chat_id"] != room {
				t.Error("Invalid readers request")
			}
			if calls.Add(1) == 1 {
				if status == 0 {
					panic(http.ErrAbortHandler)
				}
				w.WriteHeader(status)
				return
			}
			json.NewEncoder(w).Encode([]uuid.UUID{account})
		})
		ok, err := r.readers.check(t.Context(), room, account)
		retry := status == 0 || status == 502 || status == 503 || status == 504
		if retry && (calls.Load() != 2 || !ok || err != nil) || !retry && (calls.Load() != 1 || ok || !errors.Is(err, resync)) {
			t.Fatal(status, ok, err, calls.Load())
		}
	}
}

func TestChecksArrivingDuringRPCUseFreshRights(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		pending := make(chan chan bool, 2)
		waiters := newBatches(func(ctx context.Context, _ uuid.UUID, ids set[int]) (set[int], error) {
			reply := make(chan bool)
			pending <- reply
			if <-reply {
				return ids, ctx.Err()
			}
			return nil, ctx.Err()
		}, nil, "", 0)
		room := uuid.New()
		abandoned, leave := context.WithCancel(t.Context())
		first := waiters.submit(abandoned, room, 1)
		second := waiters.submit(t.Context(), room, 2)
		if first != second {
			t.Fatal("did not share a pending batch")
		}
		before := <-pending
		leave()
		if _, err := first.wait(abandoned, 1); !errors.Is(err, context.Canceled) {
			t.Fatal(err)
		}
		third := waiters.submit(t.Context(), room, 2)
		if third == second {
			t.Fatal("reused an in-flight batch")
		}
		after := <-pending
		after <- false
		before <- true
		if ok, err := second.wait(t.Context(), 2); !ok || err != nil {
			t.Fatal("other waiter cancelled", err)
		}
		if ok, err := third.wait(t.Context(), 2); ok || err != nil {
			t.Fatal("stale authorization", err)
		}
		waiters.work.Wait()
	})
}

func setConfigEnv(t *testing.T) {
	t.Helper()
	for k, v := range map[string]string{"REDIS_URL": "redis://localhost:6379", "INTERNAL_TOKEN": strings.Repeat("a", 32),
		"HEARTBEAT_RPC_KEY": strings.Repeat("b", 32), "TYPING_RPC_KEY": strings.Repeat("c", 32),
		"SESSION_CHAT_RPC_KEY": strings.Repeat("d", 32), "TYPING": "1",
		"SESSION_REALTIME_RPC_KEY": strings.Repeat("e", 32), "TEST_PRESENCE_PREFIX": ""} {
		t.Setenv("SIMPLECHAT_"+k, v)
	}
}

func TestSessionRequiresDedicatedCredential(t *testing.T) {
	setConfigEnv(t)
	for _, key := range []string{"", "short", strings.Repeat("a", 32), strings.Repeat("b", 32), strings.Repeat("c", 32), strings.Repeat("d", 32)} {
		t.Setenv("SIMPLECHAT_SESSION_REALTIME_RPC_KEY", key)
		if _, err := ConfigFromEnv(); err == nil {
			t.Fatal("accepted invalid credential")
		}
	}
	t.Setenv("SIMPLECHAT_SESSION_REALTIME_RPC_KEY", strings.Repeat("e", 32))
	cfg, err := ConfigFromEnv()
	if err != nil || cfg.session.name != "session" || cfg.identity.name != "identity" || cfg.session.key == cfg.identity.key {
		t.Fatal(err)
	}
	if cfg.channel != defaultChannel {
		t.Fatal("invalid default channel")
	}
	client := newHTTP(1, 1, time.Second)
	defer client.CloseIdleConnections()
	if client.CheckRedirect(nil, nil) != http.ErrUseLastResponse {
		t.Fatal("must not follow redirects with credentials")
	}
}

func TestActiveTargetsOnlySession(t *testing.T) {
	setConfigEnv(t)
	var attempts atomic.Int32
	identity := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		t.Error("active check reached Identity")
	}))
	defer identity.Close()
	session := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/internal/realtime/active" || r.Header.Get("X-Internal-Token") != strings.Repeat("e", 32) {
			t.Error("wrong Session route or credential")
		}
		if attempts.Add(1) <= 2 {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		fmt.Fprint(w, "[]")
	}))
	defer session.Close()
	t.Setenv("SIMPLECHAT_IDENTITY_URL", identity.URL)
	t.Setenv("SIMPLECHAT_SESSION_URL", session.URL)
	cfg, err := ConfigFromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if CheckActive(t.Context(), cfg) == nil || attempts.Load() != 2 {
		t.Fatal("Session outage must fail the active check after one retry")
	}
	if err := CheckActive(t.Context(), cfg); err != nil || attempts.Load() != 3 {
		t.Fatal("Session did not recover", err)
	}
}

func TestIsolatedPresenceChannelRequiresLoopback(t *testing.T) {
	setConfigEnv(t)
	const prefix = "test:{11111111-2222-4333-8444-55555555555a}:"
	for _, tc := range []struct {
		addr, prefix string
		valid        bool
	}{
		{"127.0.0.1:8000", prefix, true},
		{"[::1]:8000", prefix, true},
		{":8000", prefix, false},
		{"0.0.0.0:8000", prefix, false},
		{"127.0.0.1:8000", "test:{bad}:", false},
		{"127.0.0.1:8000", strings.Replace(prefix, "a", "A", 1), false},
		{"127.0.0.1:8000", prefix + "extra", false},
	} {
		t.Setenv("SIMPLECHAT_REALTIME_LISTEN", tc.addr)
		t.Setenv("SIMPLECHAT_TEST_PRESENCE_PREFIX", tc.prefix)
		cfg, err := ConfigFromEnv()
		if (err == nil) != tc.valid || (tc.valid && cfg.channel != prefix+"channel") {
			t.Fatal(tc, cfg.channel, err)
		}
	}
}

func TestBroadcastBatchesAcrossSchedulingTurns(t *testing.T) {
	for _, method := range []string{"active", "readers"} {
		t.Run(method, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				var calls atomic.Int32
				group := newBatches(func(_ context.Context, _ uuid.UUID, ids set[int]) (set[int], error) {
					calls.Add(1)
					return ids, nil
				}, nil, method, 0)
				room := uuid.New()
				start := time.Now()
				var waiters []*batch[int]
				for i := range 300 {
					waiters = append(waiters, group.submit(t.Context(), room, i))
					time.Sleep(20 * time.Microsecond)
				}
				for i, b := range waiters {
					if ok, err := b.wait(t.Context(), i); err != nil || !ok {
						t.Fatal("missing participant", i, err)
					}
				}
				group.work.Wait()
				if calls.Load() != 1 || time.Since(start) > 10*time.Millisecond {
					t.Fatalf("broadcast took %d requests in %s", calls.Load(), time.Since(start))
				}
			})
		})
	}
}

func TestBroadcastWaitsForListenersWithoutReusingRights(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		var calls atomic.Int32
		group := newBatches(func(_ context.Context, _ uuid.UUID, ids set[int]) (set[int], error) {
			calls.Add(1)
			return ids, nil
		}, nil, "active", 0)
		key := uuid.New()
		start := time.Now()
		first := group.collect(t.Context(), key, 1, 3)
		time.Sleep(12 * time.Millisecond)
		second := group.collect(t.Context(), key, 1, 3)
		third := group.collect(t.Context(), key, 2, 3)
		<-first.done
		if first != second || first != third || len(first.ids) != 2 || time.Since(start) != 12*time.Millisecond {
			t.Fatal("late listener missed the batch or duplicate grant delayed it")
		}
		start = time.Now()
		next := group.collect(t.Context(), key, 1, 3)
		<-next.done
		if next == first || time.Since(start) > 40*time.Millisecond || calls.Load() != 2 {
			t.Fatal("absent listeners stalled the group or reused rights")
		}
		group.work.Wait()
	})
}

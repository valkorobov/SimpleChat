package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/google/uuid"
	"github.com/redis/go-redis/v9"
	"go.opentelemetry.io/otel/trace"
)

func subscriber(t *testing.T, h *hub, account uuid.UUID) *socket {
	t.Helper()
	ctx, cancel := context.WithCancelCause(t.Context())
	c := &socket{grant: grant{Account: account}, stats: counters(), ctx: ctx, cancel: cancel, changes: newBox[signalKey, hint](), typing: newTyping()}
	if !h.subscribe(c) {
		t.Fatal("subscription rejected")
	}
	t.Cleanup(func() { h.unsubscribe(c); cancel(nil) })
	return c
}

func TestCoalesceByKeyAndInterruptOnlySlowSubscriber(t *testing.T) {
	h := newHub(instruments())
	h.available()
	a, b := uuid.New(), uuid.New()
	slow, fast := subscriber(t, h, a), subscriber(t, h, b)
	put := func(msg string) { h.dispatch(msg, trace.SpanContext{}) }
	for _, bad := range []string{"user:garbage", "missing colon", a.String() + ":0", a.String() + ":+1", a.String() + ":01", a.String() + ":9223372036854775808"} {
		put(bad)
	}
	for _, seq := range []int{1, 2, 10, 5} {
		put("user:" + a.String())
		put(fmt.Sprintf("%s:%d", a, seq))
		put("call:" + a.String())
		put("room:" + a.String())
	}
	if len(slow.changes.items) != 4 || len(fast.changes.items) != 1 {
		t.Fatal("unrelated private activity or dropped hints")
	}
	for _, kind := range []string{"user.changed", "chat.changed", "call.changed", "room.changed"} {
		<-slow.changes.wake
		got := slow.changes.pop()
		if got.kind != kind || got.id != a || (kind == "chat.changed" && got.seq != 10) {
			t.Fatalf("bad coalescing %+v", got)
		}
	}
	<-fast.changes.wake
	fast.changes.pop()
	for i := range 257 {
		put(uuid.NewString() + ":1")
		<-fast.changes.wake
		fast.changes.pop()
		if i < 256 && slow.ctx.Err() != nil {
			t.Fatal("unnecessary interruption")
		}
	}
	if context.Cause(slow.ctx) != resync || fast.ctx.Err() != nil || slow.stats["overflow"].Load() != 1 {
		t.Fatal("a slow subscriber affected other sockets")
	}
}

type scriptedBus struct {
	frames []any
	ping   bool
	step   func(int)
}

func (s *scriptedBus) ReceiveTimeout(_ context.Context, budget time.Duration) (any, error) {
	s.step(len(s.frames))
	frame := s.frames[0]
	s.frames = s.frames[1:]
	if err, ok := frame.(error); ok {
		return nil, err
	}
	return frame, nil
}
func (s *scriptedBus) Ping(context.Context, ...string) error { s.ping = true; return nil }
func TestRedisAckProbeAndSilentResubscription(t *testing.T) {
	s := &Server{hub: newHub(instruments()), cfg: Config{channel: defaultChannel}}
	h := s.Handler()
	health := func(want int) {
		w := httptest.NewRecorder()
		h.ServeHTTP(w, httptest.NewRequest("GET", "/health", nil))
		if w.Code != want {
			t.Fatalf("expected health %d got %d", want, w.Code)
		}
	}
	health(503)
	var c *socket
	id := uuid.New()
	ack := &redis.Subscription{Kind: "subscribe", Channel: defaultChannel}
	bus := &scriptedBus{frames: []any{ack, context.DeadlineExceeded, &redis.Pong{}, &redis.Message{Channel: defaultChannel, Payload: "user:" + id.String() + "|trace"}, ack},
		step: func(remaining int) {
			if remaining == 4 {
				health(200)
				c = subscriber(t, s.hub, id)
			}
		}}
	if err := s.receive(t.Context(), bus); err != resync || !bus.ping || c == nil || context.Cause(c.ctx) != resync || c.stats["enqueued"].Load() != 1 {
		t.Fatal("unexpected subscription history", err)
	}
	health(503)
}

func TestTypingRateWindowTTLAndOrderedReplacement(t *testing.T) {
	h := newHub(instruments())
	h.available()
	now := time.Now()
	v := typingSignal{Recipient: uuid.New(), Author: uuid.New(), Membership: uuid.New(), Source: uuid.New(), Chat: uuid.New(), Active: new(bool), Expires: seconds(now.Add(typingTTL))}
	*v.Active = true
	on, off := subscriber(t, h, v.Recipient), subscriber(t, h, v.Recipient)
	on.ready.Store(true)
	msg, _ := json.Marshal(v)
	if _, ok := parseTyping("typing:"+string(msg), now.Add(typingTTL)); ok {
		t.Fatal("accepted expired typing")
	}
	if _, ok := parseTyping("typing:"+string(msg), now.Add(-time.Second*2)); ok {
		t.Fatal("accepted future typing")
	}
	h.dispatch("typing:"+string(msg), trace.SpanContext{})
	*v.Active = false
	msg, _ = json.Marshal(v)
	h.dispatch("typing:"+string(msg), trace.SpanContext{})
	if len(off.typing.pending.items) != 0 || len(on.typing.pending.items) != 1 {
		t.Fatal("typing sent before ready or duplicated")
	}
	<-on.typing.pending.wake
	if *on.typing.pending.pop().Active {
		t.Fatal("did not replace stale start")
	}
	on.typing.offer(v, h.metrics)
	oldest := v.key()
	for range 16 {
		v.Source = uuid.New()
		on.typing.offer(v, h.metrics)
	}
	if len(on.typing.pending.items) != 16 || on.typing.pending.contains(oldest) {
		t.Fatal("pending indications not bounded")
	}
	for range 7 {
		on.typing.submit(v, h.metrics)
	}
	if len(on.typing.commands) != 6 || len(on.typing.account.seen) != 6 {
		t.Fatal("typing command burst")
	}
	if !on.typing.local.allow(now.Add(3 * time.Second)) {
		t.Fatal("window not released")
	}
	for range 18 {
		if !off.typing.account.allow(now) {
			t.Fatal("early account limit")
		}
	}
	if off.typing.account.allow(now) {
		t.Fatal("account limit bypassed across tabs")
	}
}

func TestStatsAreScopedAndDisabledByDefault(t *testing.T) {
	for _, enabled := range []bool{false, true} {
		var values stats
		if enabled {
			values = counters()
		}
		s := Server{cfg: Config{identity: target{key: "dedicated"}, stats: values}}
		handler := s.Handler()
		for _, headers := range [][]string{nil, {"wrong"}, {"dedicated", "dedicated"}, {"dedicated"}} {
			req := httptest.NewRequest("GET", "/internal/stats", nil)
			req.Header["X-Internal-Token"] = headers
			w := httptest.NewRecorder()
			handler.ServeHTTP(w, req)
			want := http.StatusForbidden
			if !enabled {
				want = 404
			} else if len(headers) == 1 && headers[0] == "dedicated" {
				want = 200
			}
			if w.Code != want {
				t.Fatal("wrong stats permission", w.Code, want)
			}
		}
	}
}

// Wakeups on different scheduler turns must not turn a single hint into
// hundreds of requests. Keep the sender out of the stub readers response so
// that this test can exercise all checks without a network or real clocks.
func TestBroadcastRechecksAllSocketsInOneBatchPerHint(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		const listeners = 300
		const messages = 5
		h := newHub(instruments())
		h.available()
		var active, readers atomic.Int64
		r := &rpc{
			active: newBatches(func(_ context.Context, _ uuid.UUID, ids set[grant]) (set[grant], error) {
				active.Add(1)
				time.Sleep(15 * time.Millisecond)
				return ids, nil
			}, nil, "active", 0),
			readers: newBatches(func(_ context.Context, _ uuid.UUID, _ set[uuid.UUID]) (set[uuid.UUID], error) {
				readers.Add(1)
				time.Sleep(20 * time.Millisecond)
				return nil, nil
			}, nil, "readers", 0),
		}
		var workers sync.WaitGroup
		for i := range listeners {
			c := &socket{ctx: t.Context(), rpc: r, grant: grant{Account: uuid.New(), Session: uuid.New(), Generation: 1}, changes: newBox[signalKey, hint]()}
			if !h.subscribe(c) {
				t.Fatal("subscribe")
			}
			workers.Go(func() {
				for range messages {
					<-c.changes.wake
					msg := c.changes.pop()
					time.Sleep(time.Duration(i) * 80 * time.Microsecond)
					if err := c.authorize(c.ctx, msg); err != nil {
						t.Error(err)
						return
					}
					if err := c.deliver(c.ctx, msg); err != nil {
						t.Error(err)
						return
					}
				}
			})
		}
		for range messages {
			h.dispatch(uuid.NewString()+":1", trace.SpanContext{})
		}
		workers.Wait()
		if active.Load() != messages || readers.Load() != messages {
			t.Fatalf("fragmented broadcast: active=%d readers=%d", active.Load(), readers.Load())
		}
	})
}

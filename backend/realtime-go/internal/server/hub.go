package server

import (
	"context"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/google/uuid"
	"go.opentelemetry.io/otel/trace"
)

// A personal hint and a chat can have the same UUID. Each signal kind has
// an independent FIFO key. Only the highest outstanding chat sequence matters.
type signalKey struct {
	kind string
	id   uuid.UUID
}
type hint struct {
	signalKey
	seq       int64
	listeners int
	parent    trace.SpanContext
	queued    time.Time
}

func decode(payload string) (hint, bool) {
	name, value, ok := strings.Cut(payload, ":")
	if !ok {
		return hint{}, false
	}
	switch name {
	case "room", "call", "user", "presence":
		id, err := uuid.Parse(value)
		return hint{signalKey: signalKey{name + ".changed", id}}, err == nil
	}
	id, err := uuid.Parse(name)
	if err != nil || len(value) == 0 || value[0] < '1' || value[0] > '9' {
		return hint{}, false
	}
	seq, err := strconv.ParseInt(value, 10, 64)
	return hint{signalKey: signalKey{"chat.changed", id}, seq: seq}, err == nil
}

// One consumer. All operations under mu are in-memory and nonblocking.
type mailbox[K comparable, V any] struct {
	mu    sync.Mutex
	order []K
	items map[K]V
	wake  chan struct{}
}

func newBox[K comparable, V any]() *mailbox[K, V] {
	return &mailbox[K, V]{items: make(map[K]V), wake: make(chan struct{}, 1)}
}

func (q *mailbox[K, V]) putLocked(k K, v V) {
	if _, ok := q.items[k]; !ok {
		q.order = append(q.order, k)
		if len(q.order) == 1 {
			q.notify()
		}
	}
	q.items[k] = v
}

func (q *mailbox[K, V]) notify() {
	select {
	case q.wake <- struct{}{}:
	default:
	}
}

func (q *mailbox[K, V]) dropOldest() V {
	key := q.order[0]
	v := q.items[key]
	delete(q.items, key)
	q.order = q.order[1:]
	return v
}

func (q *mailbox[K, V]) pop() V {
	q.mu.Lock()
	defer q.mu.Unlock()
	first := q.dropOldest()
	if len(q.order) > 0 {
		q.notify()
	}
	return first
}

func (q *mailbox[K, V]) contains(k K) bool {
	q.mu.Lock()
	defer q.mu.Unlock()
	_, ok := q.items[k]
	return ok
}

func (c *socket) offer(h hint) {
	q := c.changes
	q.mu.Lock()
	defer q.mu.Unlock()
	if c.ctx.Err() != nil {
		return
	}
	if prev, ok := q.items[h.signalKey]; ok {
		c.stats.add("merged", 1)
		h.queued = prev.queued
		if prev.seq >= h.seq {
			return
		}
	} else {
		if len(q.order) >= 256 {
			c.stats.add("overflow", 1)
			c.cancel(resync)
			return
		}
		c.stats.add("enqueued", 1)
		c.stats.observedDepth(int64(len(q.order) + 1))
	}
	q.putLocked(h.signalKey, h)
}

type hub struct {
	mu        sync.Mutex
	up        atomic.Bool
	byAccount map[uuid.UUID]map[*socket]bool
	limits    map[uuid.UUID]*window
	metrics   metrics
}

func newHub(m metrics) *hub {
	return &hub{byAccount: map[uuid.UUID]map[*socket]bool{}, limits: map[uuid.UUID]*window{}, metrics: m}
}

func (h *hub) subscribe(c *socket) bool {
	h.mu.Lock()
	defer h.mu.Unlock()
	if !h.up.Load() {
		return false
	}
	id := c.grant.Account
	if h.byAccount[id] == nil {
		h.byAccount[id] = map[*socket]bool{}
	}
	h.byAccount[id][c] = true
	if c.typing != nil {
		if h.limits[id] == nil {
			h.limits[id] = &window{max: 24}
		}
		c.typing.account = h.limits[id]
	}
	h.metrics.sockets.Add(c.ctx, 1)
	return true
}

func (h *hub) unsubscribe(c *socket) {
	h.mu.Lock()
	defer h.mu.Unlock()
	id := c.grant.Account
	peers := h.byAccount[id]
	delete(peers, c)
	if len(peers) == 0 {
		delete(h.byAccount, id)
	}
	if c.typing != nil {
		anyTyping := false
		for peer := range peers {
			if peer.typing != nil {
				anyTyping = true
				break
			}
		}
		if !anyTyping {
			delete(h.limits, id)
		}
	}
	h.metrics.sockets.Add(context.Background(), -1)
}

func (h *hub) dispatch(msg string, parent trace.SpanContext) {
	if strings.HasPrefix(msg, "typing:") {
		event, ok := parseTyping(msg, time.Now())
		if !ok {
			return
		}
		h.mu.Lock()
		defer h.mu.Unlock()
		for c := range h.byAccount[event.Recipient] {
			if c.typing != nil && c.ready.Load() {
				c.typing.offer(event, h.metrics)
			}
		}
		return
	}
	sig, ok := decode(msg)
	if !ok {
		return
	}
	sig.parent = parent
	sig.queued = time.Now()
	h.mu.Lock()
	defer h.mu.Unlock()
	if sig.kind != "chat.changed" {
		for c := range h.byAccount[sig.id] {
			c.offer(sig)
		}
		return
	}
	// Snapshot the number of potential waiters, never their rights. A
	// disconnected, busy or superseded listener cannot hold up the group
	// beyond the batching deadline.
	for _, peers := range h.byAccount {
		sig.listeners += len(peers)
	}
	for _, peers := range h.byAccount {
		for c := range peers {
			c.offer(sig)
		}
	}
}

func (h *hub) available() {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.up.Store(true)
	h.metrics.up.Record(context.Background(), 1)
}

func (h *hub) interrupt() {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.up.Store(false)
	h.metrics.up.Record(context.Background(), 0)
	for _, peers := range h.byAccount {
		for c := range peers {
			c.cancel(resync)
		}
	}
}

package server

import (
	"context"
	"encoding/json"
	jsonv2 "encoding/json/v2"
	"sync"
	"time"

	"github.com/google/uuid"
)

const typingTTL = 6 * time.Second
const typingBudget = 750 * time.Millisecond

type window struct {
	mu   sync.Mutex
	max  int
	seen []time.Time
}

func (w *window) allow(now time.Time) bool {
	w.mu.Lock()
	defer w.mu.Unlock()
	if len(w.seen) == w.max {
		if now.Sub(w.seen[0]) < 2*time.Second {
			return false
		}
		w.seen = w.seen[1:]
	}
	w.seen = append(w.seen, now)
	return true
}

type typingSignal struct {
	Recipient  uuid.UUID `json:"recipient"`
	Author     uuid.UUID `json:"author"`
	Chat       uuid.UUID `json:"chat_id"`
	Membership uuid.UUID `json:"membership_id"`
	Source     uuid.UUID `json:"source"`
	Active     *bool     `json:"active"`
	Expires    float64   `json:"expires"`
}
type typingKey struct{ chat, source uuid.UUID }

func (v typingSignal) key() typingKey { return typingKey{v.Chat, v.Source} }
func seconds(t time.Time) float64     { return float64(t.UnixMicro()) / 1e6 }

func parseTyping(s string, now time.Time) (typingSignal, bool) {
	var v typingSignal
	if len(s) > 1024 || jsonv2.Unmarshal([]byte(s[len("typing:"):]), &v) != nil {
		return v, false
	}
	return v, v.Recipient != v.Author && v.Recipient != uuid.Nil && v.Author != uuid.Nil && v.Source != uuid.Nil &&
		v.Chat != uuid.Nil && v.Membership != uuid.Nil && v.Active != nil && v.Expires > seconds(now) && v.Expires <= seconds(now.Add(typingTTL+time.Second))
}

type typingRelay struct {
	local    window
	account  *window
	commands chan typingSignal
	pending  *mailbox[typingKey, typingSignal]
	series   *typingSignal
}

func newTyping() *typingRelay {
	return &typingRelay{local: window{max: 6}, commands: make(chan typingSignal, 6), pending: newBox[typingKey, typingSignal]()}
}

func (t *typingRelay) submit(v typingSignal, m metrics) {
	now := time.Now()
	if len(t.commands) == cap(t.commands) || !t.local.allow(now) || !t.account.allow(now) {
		m.typingEvent("limited")
		return
	}
	v.Expires = seconds(now.Add(typingTTL))
	t.commands <- v
}

func (t *typingRelay) offer(v typingSignal, m metrics) {
	q := t.pending
	q.mu.Lock()
	defer q.mu.Unlock()
	if _, present := q.items[v.key()]; !present && len(q.order) >= 16 {
		q.dropOldest()
		m.typingEvent("overflow")
	}
	q.putLocked(v.key(), v)
}

func (c *socket) typingPeer(ctx context.Context, v typingSignal) (uuid.UUID, error) {
	ok, err := c.rpc.active.check(ctx, uuid.Nil, c.grant)
	if err != nil || !ok {
		return uuid.Nil, err
	}
	return c.rpc.peer(ctx, v.Author, v.Chat, v.Membership)
}

func (c *socket) updateTyping(parent context.Context, v typingSignal) {
	now := seconds(time.Now())
	if now >= v.Expires {
		return
	}
	series := c.typing.series
	if series != nil && (series.Expires <= now || series.Chat != v.Chat || series.Membership != v.Membership) {
		if !*v.Active {
			return
		}
		series = nil
		c.typing.series = nil
	}
	if !*v.Active && series == nil {
		return
	}
	ctx, cancel := context.WithTimeout(parent, typingBudget)
	defer cancel()
	v.Author = c.grant.Account
	peer, err := c.typingPeer(ctx, v)
	if err != nil {
		c.metrics.typingEvent("unavailable")
		return
	}
	if peer == uuid.Nil || peer == v.Author || v.Expires <= seconds(time.Now()) {
		c.typing.series = nil
		c.metrics.typingEvent("denied")
		return
	}
	v.Recipient = peer
	if series != nil {
		v.Source = series.Source
	} else {
		v.Source = uuid.New()
	}
	if *v.Active {
		c.typing.series = &v
	}
	body, err := json.Marshal(v)
	if err != nil || c.server.publish(ctx, append([]byte("typing:"), body...)) != nil {
		c.metrics.typingEvent("unavailable")
		return
	}
	if !*v.Active {
		c.typing.series = nil
	}
}

func (c *socket) publishTyping() {
	defer func() {
		if s := c.typing.series; s != nil {
			stop := *s
			stop.Active = new(bool)
			c.updateTyping(context.Background(), stop)
		}
	}()
	for c.ctx.Err() == nil {
		select {
		case <-c.ctx.Done():
			return
		case v := <-c.typing.commands:
			c.updateTyping(c.ctx, v)
		}
	}
}

func (c *socket) deliverTyping() {
	q := c.typing.pending
	for c.ctx.Err() == nil {
		select {
		case <-c.ctx.Done():
			return
		case <-q.wake:
		}
		v := q.pop()
		if v.Expires <= seconds(time.Now()) {
			continue
		}
		check, cancel := context.WithTimeout(c.ctx, typingBudget)
		peer, err := c.typingPeer(check, v)
		cancel()
		if err != nil {
			c.metrics.typingEvent("unavailable")
			continue
		}
		if peer != c.grant.Account || q.contains(v.key()) || seconds(time.Now()) >= v.Expires || !c.write.TryLock() {
			c.metrics.typingEvent("dropped")
			continue
		}
		err = c.writeLocked(map[string]any{"v": 1, "type": "typing", "chat_id": v.Chat, "source": v.Source, "active": *v.Active}, time.Now().Add(writeLimit))
		c.write.Unlock()
		if err != nil {
			c.cancel(err)
			return
		}
		c.metrics.typingEvent("delivered")
	}
}

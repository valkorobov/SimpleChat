package server

import (
	"context"
	"encoding/json"
	"sync/atomic"
	"time"

	"github.com/google/uuid"
)

func (r *rpc) connect(ctx context.Context, account, connection uuid.UUID) bool {
	r.stats.add("presence_connect", 1)
	body, err := r.post(ctx, r.cfg.presence, "connect", map[string]any{"account_id": account, "connection_id": connection, "confirmed_at": time.Now().UTC()})
	var registered bool
	if err != nil || json.Unmarshal(body, &registered) != nil || !registered {
		r.stats.add("presence_failed", 1)
		return false
	}
	return true
}

func (r *rpc) renew(ctx context.Context, _ uuid.UUID, ids set[uuid.UUID]) (set[uuid.UUID], error) {
	r.stats.add("presence_renew", 1)
	r.stats.add("presence_requested", int64(len(ids)))
	body, err := r.post(ctx, r.cfg.presence, "renew", map[string][]uuid.UUID{"ids": ids.slice()})
	if err == nil {
		var accepted set[uuid.UUID]
		accepted, err = parseIDs(body)
		if err == nil {
			for id := range accepted {
				if !ids[id] {
					delete(accepted, id)
				}
			}
			r.stats.add("presence_renewed", int64(len(accepted)))
			return accepted, nil
		}
	}
	r.stats.add("presence_failed", 1)
	return nil, resync
}

func (r *rpc) disconnect(connection uuid.UUID, lost bool) {
	r.stats.add("presence_disconnect", 1)
	if lost {
		r.stats.add("lost", 1)
	}
	_, err := r.post(context.Background(), r.cfg.presence, "disconnect", map[string]any{"connection_id": connection, "lost": lost})
	if err != nil {
		r.stats.add("presence_failed", 1)
	}
}

const pingInterval = 10 * time.Second
const (
	idle int32 = iota
	waiting
	confirmed
)

type heartbeat struct {
	rpc         *rpc
	id, account uuid.UUID
	next        time.Time
	registered  bool
	state       atomic.Int32
	lost        atomic.Bool
	pending     *batch[uuid.UUID]
}

func (h *heartbeat) open(ctx context.Context, account uuid.UUID) {
	h.account = account
	h.id = uuid.New()
	init, cancel := context.WithTimeout(ctx, time.Second)
	defer cancel()
	h.registered = h.rpc.connect(init, account, h.id)
	h.next = time.Now().Add(pingInterval)
}

func (h *heartbeat) pong() bool {
	if !h.state.CompareAndSwap(waiting, confirmed) {
		return false
	}
	h.rpc.stats.add("pong", 1)
	return true
}

// Called only after checking the socket's current session. A failed
// registration is retried in the background only on the next fresh pong.
func (h *heartbeat) due(ctx context.Context, now time.Time) (bool, error) {
	if h.pending != nil {
		select {
		case <-h.pending.done:
			h.registered = h.pending.result[h.id]
			h.pending = nil
		default:
		}
	}
	if h.state.CompareAndSwap(confirmed, idle) && h.pending == nil {
		if h.registered {
			h.pending = h.rpc.renewals.submit(ctx, uuid.Nil, h.id)
		} else {
			q := &batch[uuid.UUID]{done: make(chan struct{})}
			h.pending = q
			go func() {
				if h.rpc.connect(context.Background(), h.account, h.id) {
					q.result = set[uuid.UUID]{h.id: true}
				}
				close(q.done)
			}()
		}
	}
	if now.Before(h.next) {
		return false, nil
	}
	if !h.state.CompareAndSwap(idle, waiting) {
		// A concurrent pong wins over expiry and will be consumed on the next turn.
		if h.state.Load() == confirmed {
			return false, nil
		}
		h.lost.Store(true)
		return false, resync
	}
	h.next = now.Add(pingInterval)
	h.rpc.stats.add("ping", 1)
	return true, nil
}

func (h *heartbeat) close() {
	if h.id == uuid.Nil {
		return
	}
	if h.pending != nil {
		<-h.pending.done
	}
	h.rpc.disconnect(h.id, h.lost.Load())
}

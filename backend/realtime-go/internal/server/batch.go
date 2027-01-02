package server

import (
	"context"
	"sync"
	"time"

	"github.com/google/uuid"
)

type set[T comparable] map[T]bool

func (s set[T]) slice() []T {
	ids := make([]T, 0, len(s))
	for id := range s {
		ids = append(ids, id)
	}
	return ids
}

type batch[T comparable] struct {
	ids     set[T]
	waiters int
	full    chan struct{}
	done    chan struct{}
	result  set[T]
	err     error
}

func (b *batch[T]) wait(ctx context.Context, id T) (bool, error) {
	select {
	case <-ctx.Done():
		return false, ctx.Err()
	case <-b.done:
		return b.result[id], b.err
	}
}

type fetch[T comparable] func(context.Context, uuid.UUID, set[T]) (set[T], error)

type batches[T comparable] struct {
	mu      sync.Mutex
	pending map[uuid.UUID]*batch[T]
	work    sync.WaitGroup
	read    fetch[T]
	stats   stats
	method  string
	max     int
}

func newBatches[T comparable](read fetch[T], s stats, method string, max int) *batches[T] {
	return &batches[T]{pending: map[uuid.UUID]*batch[T]{}, read: read, stats: s, method: method, max: max}
}

func (b *batches[T]) submit(ctx context.Context, key uuid.UUID, id T) *batch[T] {
	return b.collect(ctx, key, id, 0)
}

func (b *batches[T]) collect(ctx context.Context, key uuid.UUID, id T, listeners int) *batch[T] {
	if b.method != "" {
		b.stats.add(b.method+"_checks", 1)
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	q := b.pending[key]
	if q == nil || b.max != 0 && len(q.ids) >= b.max {
		q = &batch[T]{ids: set[T]{}, done: make(chan struct{})}
		b.pending[key] = q
		start := time.Now()
		b.work.Add(1)
		// Different sockets often wake on different scheduler turns. Finish
		// a broadcast as soon as its listeners have dequeued the hint. A busy
		// socket or a coalesced hint must not stall other listeners. The
		// deadline runs from the first waiter and never slides.
		delay := 250 * time.Microsecond
		if listeners > 0 {
			delay = 40 * time.Millisecond
			q.full = make(chan struct{}, 1)
		} else if b.method != "" {
			delay = 8 * time.Millisecond
		}
		timer := time.NewTimer(delay)
		go func() {
			defer b.work.Done()
			select {
			case <-timer.C:
			case <-q.full:
				timer.Stop()
			}
			b.mu.Lock()
			if b.pending[key] == q {
				delete(b.pending, key)
			}
			b.mu.Unlock()
			if b.method != "" {
				b.stats.add(b.method+"_batch_us", elapsed(start))
			}
			// Individual waiters can abandon the batch. The HTTP call has its
			// own deadline and must still complete for every remaining waiter.
			sent := time.Now()
			q.result, q.err = b.read(context.WithoutCancel(ctx), key, q.ids)
			if b.method != "" {
				b.stats.add(b.method+"_rpc_us", elapsed(sent))
				if q.err != nil {
					b.stats.add(b.method+"_failures", 1)
				} else {
					b.stats.add(b.method+"_results", int64(len(q.result)))
				}
			}
			close(q.done)
		}()
	}
	q.ids[id] = true
	q.waiters++
	if listeners > 0 && q.waiters == listeners {
		// Several sockets may share one grant. Count waiters separately
		// from the IDs sent to the owner.
		select {
		case q.full <- struct{}{}:
		default:
		}
	}
	return q
}

func (b *batches[T]) check(ctx context.Context, key uuid.UUID, id T) (bool, error) {
	return b.checkGroup(ctx, key, id, 0)
}

func (b *batches[T]) checkGroup(ctx context.Context, key uuid.UUID, id T, listeners int) (bool, error) {
	if ctx.Err() != nil {
		return false, ctx.Err()
	}
	return b.collect(ctx, key, id, listeners).wait(ctx, id)
}

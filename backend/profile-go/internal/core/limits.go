package core

import (
	"container/list"
	"errors"
	"math"
	"strconv"
	"sync"
	"time"
)

type bucket struct {
	key       string
	remaining float64
	last      time.Time
}

// Keep the same process-local bounds, refill and eviction order as RequestLimits.
type buckets struct {
	mu      sync.Mutex
	rate    float64
	entries map[string]*list.Element
	order   list.List
}

func newBuckets(name string, fallback int) (*buckets, error) {
	n, err := strconv.Atoi(setting(name, strconv.Itoa(fallback)))
	if err != nil || n < 1 || n > 100_000 {
		return nil, errors.New("invalid SIMPLECHAT_" + name)
	}
	return &buckets{rate: float64(n), entries: make(map[string]*list.Element)}, nil
}

func (b *buckets) charge(key string, now time.Time) int {
	b.mu.Lock()
	defer b.mu.Unlock()
	elem := b.entries[key]
	if elem == nil {
		if len(b.entries) >= 2048 {
			old := b.order.Remove(b.order.Front()).(*bucket)
			delete(b.entries, old.key)
		}
		elem = b.order.PushBack(&bucket{key: key, remaining: b.rate, last: now})
		b.entries[key] = elem
	} else {
		b.order.MoveToBack(elem)
	}
	entry := elem.Value.(*bucket)
	if now.After(entry.last) {
		entry.remaining = min(b.rate, entry.remaining+now.Sub(entry.last).Seconds()*b.rate/60)
		entry.last = now
	}
	if entry.remaining < 1 {
		return int(math.Ceil((1 - entry.remaining) * 60 / b.rate))
	}
	entry.remaining--
	return 0
}

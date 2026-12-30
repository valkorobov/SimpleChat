package server

import (
	"context"
	"sync/atomic"
	"time"

	"github.com/google/uuid"

	"simplechat/chat-write/internal/write"
)

type admission struct {
	slots                                        chan struct{}
	instance                                     string
	waiting, admitted, waited, rejected, actions atomic.Int64
	waitUS, identityUS, executeUS                atomic.Int64
}

func newAdmission(n int) *admission {
	a := &admission{instance: uuid.NewString()}
	if n > 0 {
		a.slots = make(chan struct{}, n)
	}
	return a
}

func (a *admission) enter(ctx context.Context, values map[string]int64) bool {
	write.MarkStorage(values, "admission_start_us")
	if a.slots == nil {
		write.MarkStorage(values, "admitted_us")
		a.admitted.Add(1)
		return true
	}
	select {
	case a.slots <- struct{}{}:
	default:
		n := a.waiting.Add(1)
		defer a.waiting.Add(-1)
		if n > 128 {
			a.rejected.Add(1)
			return false
		}
		start := time.Now()
		if values != nil {
			defer func() { values["wait"] = time.Since(start).Microseconds() }()
		}
		a.waited.Add(1)
		timer := time.NewTimer(10 * time.Second)
		defer timer.Stop()
		select {
		case a.slots <- struct{}{}:
		case <-timer.C:
			a.rejected.Add(1)
			return false
		case <-ctx.Done():
			a.rejected.Add(1)
			return false
		}
		a.waitUS.Add(time.Since(start).Microseconds())
	}
	write.MarkStorage(values, "admitted_us")
	a.admitted.Add(1)
	return true
}

func (a *admission) leave(values map[string]int64) {
	// Record just before releasing: the next waiter may run immediately.
	write.MarkStorage(values, "released_us")
	if a.slots != nil {
		<-a.slots
	}
}

func (a *admission) counters(timings map[string]int64) map[string]any {
	timings["wait"] = a.waitUS.Load()
	timings["identity"] = a.identityUS.Load()
	timings["execute"] = a.executeUS.Load()
	return map[string]any{
		"instance": a.instance, "admitted": a.admitted.Load(), "waited": a.waited.Load(),
		"rejected": a.rejected.Load(), "actions": a.actions.Load(), "timings_us": timings,
	}
}

package worker

import (
	"context"
	"testing"
	"testing/synctest"
	"time"
)

func TestDispatcherWakeAfterEmptySnapshot(t *testing.T) {
	for _, tc := range []struct {
		name        string
		commitLocal bool
		delay       time.Duration
	}{
		{"local commit during empty claim", true, 0},
		{"other replica or retry", false, time.Second},
	} {
		t.Run(tc.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				signal := make(chan struct{}, 1)
				signal <- struct{}{} // stale hint, predates the first snapshot
				next := &lease{channel: "web"}
				calls := 0
				start := time.Now()
				got, err := waitForJob(t.Context(), next.channel, signal, func(context.Context) (*lease, error) {
					calls++
					if calls == 1 {
						if len(signal) != 0 {
							t.Fatal("previous hint was not consumed before the query")
						}
						if tc.commitLocal {
							signal <- struct{}{}
						}
						return nil, nil
					}
					return next, nil
				})
				if got != next || err != nil || calls != 2 || time.Since(start) != tc.delay {
					t.Fatalf("calls=%d delay=%s err=%v", calls, time.Since(start), err)
				}
			})
		})
	}
}

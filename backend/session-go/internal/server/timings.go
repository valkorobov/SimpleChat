package server

import (
	"context"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

// Timings are local to a single diagnostic RPC and omitted on production paths.
type timings map[string]int64

func (t timings) start() time.Time {
	if t == nil {
		return time.Time{}
	}
	return time.Now()
}

func (t timings) observe(name string, start time.Time) {
	if t != nil {
		t[name] = time.Since(start).Microseconds()
	}
}

type traceKey struct{}
type acquireTrace struct {
	connectStart, pingStart time.Time
	connect, ping           time.Duration
}

func (a *acquireTrace) record(t timings, prefix string) {
	t[prefix+"connect"] = a.connect.Microseconds()
	t[prefix+"ping"] = a.ping.Microseconds()
	// Also includes pool bookkeeping and scheduling, not just queue time.
	t[prefix+"pool_wait"] = max(0, t[prefix+"acquire"]-t[prefix+"connect"]-t[prefix+"ping"])
}

// pgx creates a connection in a separate goroutine. Its measurements are
// read only after Acquire succeeds, never on a cancelled acquisition.
func measurePool(cfg *pgxpool.Config) {
	cfg.BeforeConnect = func(ctx context.Context, _ *pgx.ConnConfig) error {
		if a, ok := ctx.Value(traceKey{}).(*acquireTrace); ok {
			a.connectStart = time.Now()
		}
		return nil
	}
	cfg.AfterConnect = func(ctx context.Context, conn *pgx.Conn) error {
		err := verifyAccess(ctx, conn)
		if a, ok := ctx.Value(traceKey{}).(*acquireTrace); ok {
			a.connect = time.Since(a.connectStart)
		}
		return err
	}
	cfg.ShouldPing = func(ctx context.Context, params pgxpool.ShouldPingParams) bool {
		// Match pgxpool's idle threshold.
		ping := params.IdleDuration > time.Second
		if a, ok := ctx.Value(traceKey{}).(*acquireTrace); ok {
			a.pingStart = time.Time{}
			if ping {
				a.pingStart = time.Now()
			}
		}
		return ping
	}
	cfg.PrepareConn = func(ctx context.Context, _ *pgx.Conn) (bool, error) {
		if a, ok := ctx.Value(traceKey{}).(*acquireTrace); ok && !a.pingStart.IsZero() {
			a.ping = time.Since(a.pingStart)
		}
		return true, nil
	}
}

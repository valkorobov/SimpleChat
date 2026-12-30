package write

import (
	"context"
	"strings"
	"sync/atomic"
	"time"

	"github.com/jackc/pgx/v5"
)

// Probe is enabled only on the disposable diagnostic stack. No SQL,
// parameters, payloads or per-request identifiers leave the process.
type Probe struct {
	sql, batch, commit, view atomic.Int64
}

func (p *Probe) Timings() map[string]int64 {
	return map[string]int64{
		"sql": p.sql.Load(), "batch": p.batch.Load(),
		"commit": p.commit.Load(), "view": p.view.Load(),
	}
}

type timingKey struct{}
type measurement struct {
	start time.Time
	cost  *atomic.Int64
}

func (p *Probe) TraceQueryStart(ctx context.Context, _ *pgx.Conn, data pgx.TraceQueryStartData) context.Context {
	cost := &p.sql
	if strings.EqualFold(data.SQL, "commit") {
		cost = &p.commit
	}
	return context.WithValue(ctx, timingKey{}, measurement{time.Now(), cost})
}

func (p *Probe) TraceBatchStart(ctx context.Context, _ *pgx.Conn, _ pgx.TraceBatchStartData) context.Context {
	return context.WithValue(ctx, timingKey{}, measurement{time.Now(), &p.batch})
}

func finish(ctx context.Context) {
	m := ctx.Value(timingKey{}).(measurement)
	m.cost.Add(time.Since(m.start).Microseconds())
}

func (*Probe) TraceQueryEnd(ctx context.Context, _ *pgx.Conn, _ pgx.TraceQueryEndData) {
	finish(ctx)
}

// Measure the whole round trip once, including waits for advisory and row locks.
func (*Probe) TraceBatchQuery(context.Context, *pgx.Conn, pgx.TraceBatchQueryData) {}
func (*Probe) TraceBatchEnd(ctx context.Context, _ *pgx.Conn, _ pgx.TraceBatchEndData) {
	finish(ctx)
}

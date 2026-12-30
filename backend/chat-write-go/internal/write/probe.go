package write

import (
	"context"
	"strings"
	"sync/atomic"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

// Probe is enabled only on the disposable diagnostic stack. Only durations
// and fixed stage labels are collected, never SQL, arguments or payloads.
type Probe struct {
	sql, batch, commit, view atomic.Int64
}

func (p *Probe) Timings() map[string]int64 {
	return map[string]int64{
		"sql": p.sql.Load(), "batch": p.batch.Load(),
		"commit": p.commit.Load(), "view": p.view.Load(),
	}
}

type requestKey struct{}
type stageKey struct{}
type acquireKey struct{}

// WithTimings attributes database work to one synchronous command. The
// request handler owns this map until the final response has been written.
func WithTimings(ctx context.Context) (context.Context, map[string]int64) {
	values := map[string]int64{
		"wait": 0, "identity": 0, "execute": 0, "pool_acquire": 0,
		"sql": 0, "batch": 0, "commit": 0, "view": 0,
		"lock_chats": 0, "receipt": 0, "access": 0,
		"insert": 0, "advance": 0, "journal": 0,
	}
	return context.WithValue(ctx, requestKey{}, values), values
}

func Timings(ctx context.Context) map[string]int64 {
	values, _ := ctx.Value(requestKey{}).(map[string]int64)
	return values
}

func (o *operation) stage(name string) context.Context {
	if o.probe == nil {
		return o.ctx
	}
	return context.WithValue(o.ctx, stageKey{}, name)
}

func (*Probe) TraceAcquireStart(ctx context.Context, _ *pgxpool.Pool, _ pgxpool.TraceAcquireStartData) context.Context {
	return context.WithValue(ctx, acquireKey{}, time.Now())
}

func (*Probe) TraceAcquireEnd(ctx context.Context, _ *pgxpool.Pool, _ pgxpool.TraceAcquireEndData) {
	if values := Timings(ctx); values != nil {
		values["pool_acquire"] += time.Since(ctx.Value(acquireKey{}).(time.Time)).Microseconds()
	}
}

type timingKey struct{}
type measurement struct {
	start time.Time
	cost  *atomic.Int64
	name  string
}

func (p *Probe) TraceQueryStart(ctx context.Context, _ *pgx.Conn, data pgx.TraceQueryStartData) context.Context {
	cost, name := &p.sql, "sql"
	if strings.EqualFold(data.SQL, "commit") {
		cost, name = &p.commit, "commit"
	}
	return context.WithValue(ctx, timingKey{}, measurement{time.Now(), cost, name})
}

func (p *Probe) TraceBatchStart(ctx context.Context, _ *pgx.Conn, _ pgx.TraceBatchStartData) context.Context {
	return context.WithValue(ctx, timingKey{}, measurement{time.Now(), &p.batch, "batch"})
}

func finish(ctx context.Context) {
	m := ctx.Value(timingKey{}).(measurement)
	us := time.Since(m.start).Microseconds()
	m.cost.Add(us)
	// AfterConnect can continue in the background after cancellation. Its
	// role check belongs to acquisition and must not touch the request map.
	if ctx.Value(acquireKey{}) != nil {
		return
	}
	if values := Timings(ctx); values != nil {
		values[m.name] += us
		if name, ok := ctx.Value(stageKey{}).(string); ok {
			values[name] += us
		}
	}
}

func (*Probe) TraceQueryEnd(ctx context.Context, _ *pgx.Conn, _ pgx.TraceQueryEndData) {
	finish(ctx)
}

// Measure the whole round trip once, including waits for advisory and row locks.
func (*Probe) TraceBatchQuery(context.Context, *pgx.Conn, pgx.TraceBatchQueryData) {}
func (*Probe) TraceBatchEnd(ctx context.Context, _ *pgx.Conn, _ pgx.TraceBatchEndData) {
	finish(ctx)
}

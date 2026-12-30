package write

import (
	"context"
	"os"
	"strconv"
	"strings"
	"sync/atomic"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
	"golang.org/x/sys/unix"
)

// Probe is enabled only on the disposable diagnostic stack. Never retain
// SQL, arguments, error messages or payloads.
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
	// WithTimings is called only for traced sends. The storage collector
	// needs each COMMIT separately, including preflight transactions.
	if os.Getenv("SIMPLECHAT_STORAGE_DIAGNOSTICS") == "1" {
		values["commit_count"] = 0
	}
	return context.WithValue(ctx, requestKey{}, values), values
}

// time.Since measures durations inside Go. The PostgreSQL sampler on the
// same Linux host also needs a common origin, independent of process start.
func monotonicUS() int64 {
	var ts unix.Timespec
	if unix.ClockGettime(unix.CLOCK_MONOTONIC, &ts) != nil {
		return 0 // mark the sample incomplete, never substitute wall time
	}
	return ts.Nano() / 1000
}

// MarkStorage records an admission boundary only for storage diagnostics.
func MarkStorage(values map[string]int64, name string) {
	if _, enabled := values["commit_count"]; enabled {
		values[name] = monotonicUS()
	}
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
	start         time.Time
	cost          *atomic.Int64
	name          string
	commitStartUS int64
}

func (p *Probe) TraceQueryStart(ctx context.Context, _ *pgx.Conn, data pgx.TraceQueryStartData) context.Context {
	m := measurement{start: time.Now(), cost: &p.sql, name: "sql"}
	if strings.EqualFold(data.SQL, "commit") {
		m.cost, m.name = &p.commit, "commit"
		if ctx.Value(acquireKey{}) == nil {
			if _, enabled := Timings(ctx)["commit_count"]; enabled {
				m.commitStartUS = monotonicUS()
			}
		}
	}
	return context.WithValue(ctx, timingKey{}, m)
}

func (p *Probe) TraceBatchStart(ctx context.Context, _ *pgx.Conn, _ pgx.TraceBatchStartData) context.Context {
	return context.WithValue(ctx, timingKey{}, measurement{start: time.Now(), cost: &p.batch, name: "batch"})
}

func finish(ctx context.Context) (measurement, map[string]int64) {
	m := ctx.Value(timingKey{}).(measurement)
	us := time.Since(m.start).Microseconds()
	m.cost.Add(us)
	// AfterConnect can continue in the background after cancellation. Its
	// role check belongs to acquisition and must not touch the request map.
	if ctx.Value(acquireKey{}) != nil {
		return m, nil
	}
	values := Timings(ctx)
	if values != nil {
		values[m.name] += us
		if name, ok := ctx.Value(stageKey{}).(string); ok {
			values[name] += us
		}
	}
	return m, values
}

func (*Probe) TraceQueryEnd(ctx context.Context, conn *pgx.Conn, data pgx.TraceQueryEndData) {
	m, values := finish(ctx)
	if _, enabled := values["commit_count"]; enabled && m.name == "commit" {
		recordCommit(values, m.commitStartUS, monotonicUS(), conn.PgConn().PID(), data)
	}
}

func recordCommit(values map[string]int64, start, end int64, pid uint32, data pgx.TraceQueryEndData) {
	prefix := "commit_" + strconv.FormatInt(values["commit_count"], 10)
	values[prefix+"_start_us"] = start
	values[prefix+"_end_us"] = end
	values[prefix+"_pid"] = int64(pid)
	// PostgreSQL can report a ROLLBACK tag without a query error.
	values[prefix+"_ok"] = 0
	if data.Err == nil && data.CommandTag.String() == "COMMIT" {
		values[prefix+"_ok"] = 1
	}
	values["commit_count"]++
}

// Measure the whole round trip once, including waits for advisory and row locks.
func (*Probe) TraceBatchQuery(context.Context, *pgx.Conn, pgx.TraceBatchQueryData) {}
func (*Probe) TraceBatchEnd(ctx context.Context, _ *pgx.Conn, _ pgx.TraceBatchEndData) {
	finish(ctx)
}

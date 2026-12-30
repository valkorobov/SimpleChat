package write

import (
	"context"
	"errors"
	"maps"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"
)

func TestRequestTimings(t *testing.T) {
	t.Setenv("SIMPLECHAT_STORAGE_DIAGNOSTICS", "0")
	var p Probe
	first, a := WithTimings(t.Context())
	second, b := WithTimings(t.Context())
	op := operation{ctx: first, probe: &p}

	// A connection can keep initializing after an acquire has been cancelled.
	// Its grants check counts only in the global database totals.
	pool := p.TraceAcquireStart(first, nil, pgxpool.TraceAcquireStartData{})
	grants := p.TraceQueryStart(pool, nil, pgx.TraceQueryStartData{SQL: "private grants check"})
	insert := p.TraceQueryStart(op.stage("insert"), nil, pgx.TraceQueryStartData{SQL: "private insert"})
	locks := p.TraceBatchStart(op.stage("lock_chats"), nil, pgx.TraceBatchStartData{})
	commit := p.TraceQueryStart(second, nil, pgx.TraceQueryStartData{SQL: "COMMIT"})
	time.Sleep(time.Millisecond)
	p.TraceAcquireEnd(pool, nil, pgxpool.TraceAcquireEndData{})
	p.TraceQueryEnd(grants, nil, pgx.TraceQueryEndData{})
	p.TraceQueryEnd(insert, nil, pgx.TraceQueryEndData{})
	p.TraceBatchEnd(locks, nil, pgx.TraceBatchEndData{})
	p.TraceQueryEnd(commit, nil, pgx.TraceQueryEndData{})

	if a["pool_acquire"] == 0 || a["insert"] == 0 || a["insert"] != a["sql"] ||
		a["lock_chats"] == 0 || a["lock_chats"] != a["batch"] || a["commit"] != 0 {
		t.Fatal(a)
	}
	if b["pool_acquire"] != 0 || b["sql"] != 0 || b["batch"] != 0 || b["commit"] == 0 {
		t.Fatal(b)
	}
	if p.Timings()["sql"] <= a["sql"] || p.Timings()["commit"] != b["commit"] {
		t.Fatal(p.Timings())
	}
	if Timings(context.Background()) != nil {
		t.Fatal("enabled without a diagnostic context")
	}
	if _, ok := b["commit_count"]; ok {
		t.Fatal("storage diagnostics should be opt-in")
	}
}

func TestCommitIntervals(t *testing.T) {
	t.Setenv("SIMPLECHAT_STORAGE_DIAGNOSTICS", "1")
	var p Probe
	ctx, values := WithTimings(t.Context())
	first := monotonicUS()
	commit := p.TraceQueryStart(ctx, nil, pgx.TraceQueryStartData{SQL: "commit"})
	m, _ := finish(commit)
	last := monotonicUS()
	if first <= 0 || m.commitStartUS < first || m.commitStartUS > last {
		t.Fatal("invalid monotonic clock")
	}
	// Each attempt has its own clock interval and result. Do not retain
	// database error details, including strings from a failed transaction.
	values = map[string]int64{"commit_count": 0}
	recordCommit(values, 11, 12, 21, pgx.TraceQueryEndData{CommandTag: pgconn.NewCommandTag("COMMIT")})
	recordCommit(values, 14, 17, 22, pgx.TraceQueryEndData{CommandTag: pgconn.NewCommandTag("ROLLBACK")})
	recordCommit(values, 20, 25, 22, pgx.TraceQueryEndData{Err: errors.New("private")})
	want := map[string]int64{
		"commit_count":      3,
		"commit_0_start_us": 11, "commit_0_end_us": 12, "commit_0_pid": 21, "commit_0_ok": 1,
		"commit_1_start_us": 14, "commit_1_end_us": 17, "commit_1_pid": 22, "commit_1_ok": 0,
		"commit_2_start_us": 20, "commit_2_end_us": 25, "commit_2_pid": 22, "commit_2_ok": 0,
	}
	if !maps.Equal(values, want) {
		t.Fatal(values)
	}
}

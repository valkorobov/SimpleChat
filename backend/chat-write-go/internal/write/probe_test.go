package write

import (
	"context"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

func TestRequestTimings(t *testing.T) {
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
}

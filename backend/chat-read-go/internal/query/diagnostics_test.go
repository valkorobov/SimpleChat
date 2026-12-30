package query

import (
	"context"
	"testing"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"
)

func TestDiagnosticStagesAndRows(t *testing.T) {
	var d Diagnostics
	values := make(map[string]int64)
	ctx := WithMetrics(t.Context(), values)
	run := func(ctx context.Context, sql, tag string) {
		start := d.TraceQueryStart(ctx, nil, pgx.TraceQueryStartData{SQL: sql})
		d.TraceQueryEnd(start, nil, pgx.TraceQueryEndData{CommandTag: pgconn.NewCommandTag(tag)})
	}
	acquire := d.TraceAcquireStart(ctx, nil, pgxpool.TraceAcquireStartData{})
	run(acquire, "connection validation", "SELECT 1")
	d.TraceAcquireEnd(acquire, nil, pgxpool.TraceAcquireEndData{})
	run(t.Context(), "health", "SELECT 1")
	run(ctx, "begin isolation level repeatable read read only", "BEGIN")
	run(ctx, snapshotEntries, "SELECT 200")
	run(ctx, ownAvatar, "SELECT 1")
	run(ctx, snapshotPreviews, "SELECT 7")
	run(ctx, "SELECT history", "SELECT 51")
	run(ctx, "commit", "COMMIT")
	for _, name := range []string{"pool_acquire", "begin", "commit", "entries", "avatar", "previews", "sql"} {
		if _, ok := values[name]; !ok {
			t.Errorf("missing %s", name)
		}
	}
	if values["entries_rows"] != 200 || values["previews_rows"] != 7 || values["avatar_rows"] != 1 || values["rows"] != 259 {
		t.Fatal(values)
	}
	if len(values) != 11 || values["sql"] < values["entries"]+values["previews"]+values["avatar"] {
		t.Fatal(values)
	}
}

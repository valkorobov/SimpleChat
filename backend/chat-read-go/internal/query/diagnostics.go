package query

import (
	"context"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

// Diagnostics is installed only on a disposable reader. Each request owns
// its map and runs the queries on a single connection, sequentially.
type Diagnostics struct{}
type metricsKey struct{}
type acquireKey struct{}
type statementKey struct{}

func WithMetrics(ctx context.Context, values map[string]int64) context.Context {
	return context.WithValue(ctx, metricsKey{}, values)
}

func (Diagnostics) TraceAcquireStart(ctx context.Context, _ *pgxpool.Pool, _ pgxpool.TraceAcquireStartData) context.Context {
	return context.WithValue(ctx, acquireKey{}, time.Now())
}

func (Diagnostics) TraceAcquireEnd(ctx context.Context, _ *pgxpool.Pool, _ pgxpool.TraceAcquireEndData) {
	if values, ok := ctx.Value(metricsKey{}).(map[string]int64); ok {
		values["pool_acquire"] += time.Since(ctx.Value(acquireKey{}).(time.Time)).Microseconds()
	}
}

type statement struct {
	start time.Time
	stage string
}

func (Diagnostics) TraceQueryStart(ctx context.Context, _ *pgx.Conn, data pgx.TraceQueryStartData) context.Context {
	// Connection verification belongs to acquisition. A connection can
	// finish opening after the requesting handler has already returned.
	if ctx.Value(acquireKey{}) != nil || ctx.Value(metricsKey{}) == nil {
		return ctx
	}
	var stage string
	switch {
	case data.SQL == snapshotEntries:
		stage = "entries"
	case data.SQL == snapshotPreviews:
		stage = "previews"
	case data.SQL == ownAvatar:
		stage = "avatar"
	case strings.HasPrefix(data.SQL, "begin"):
		stage = "begin"
	case data.SQL == "commit" || data.SQL == "rollback":
		stage = data.SQL
	}
	return context.WithValue(ctx, statementKey{}, statement{time.Now(), stage})
}

func (Diagnostics) TraceQueryEnd(ctx context.Context, _ *pgx.Conn, data pgx.TraceQueryEndData) {
	call, ok := ctx.Value(statementKey{}).(statement)
	if !ok {
		return
	}
	elapsed := time.Since(call.start).Microseconds()
	values := ctx.Value(metricsKey{}).(map[string]int64)
	if call.stage != "" {
		values[call.stage] += elapsed
	}
	switch call.stage {
	case "begin", "commit", "rollback":
		return
	}
	// QueryEnd is called when rows close, so SQL here includes transfer,
	// scanning and any per-row conversions, unlike server execution time.
	values["sql"] += elapsed
	values["rows"] += data.CommandTag.RowsAffected()
	if call.stage != "" {
		values[call.stage+"_rows"] += data.CommandTag.RowsAffected()
	}
}

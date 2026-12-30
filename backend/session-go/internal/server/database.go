package server

import (
	"context"
	_ "embed"
	"errors"
	"os"
	"strconv"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgtype"
	"github.com/jackc/pgx/v5/pgxpool"
)

//go:embed grants.sql
var grantsSQL string

func verifyAccess(ctx context.Context, conn *pgx.Conn) error {
	var ok bool
	err := conn.QueryRow(ctx, `SELECT current_user='sc_session' AND session_user='sc_session'
		AND current_setting('simplechat.service',true)='identity'
		AND current_setting('application_name')='session' AND (`+grantsSQL+`)`).Scan(&ok)
	if err != nil || !ok {
		return errors.New("invalid Session role or grants")
	}
	conn.TypeMap().RegisterType(&pgtype.Type{
		Name: "timestamptz", OID: pgtype.TimestamptzOID,
		Codec: &pgtype.TimestamptzCodec{ScanLocation: time.UTC},
	})
	return nil
}

func poolConfig(diagnostics bool) (*pgxpool.Config, error) {
	size := 8
	if value := os.Getenv("SIMPLECHAT_SESSION_POOL_SIZE"); value != "" {
		n, err := strconv.Atoi(value)
		if err != nil || n < 1 || n > 15 {
			return nil, errors.New("invalid Session pool size")
		}
		size = n
	}
	url := strings.Replace(os.Getenv("SIMPLECHAT_DATABASE_URL"), "postgresql+asyncpg://", "postgresql://", 1)
	cfg, err := pgxpool.ParseConfig(url)
	if url == "" || err != nil || cfg.ConnConfig.User != "sc_session" || cfg.ConnConfig.Database != "identity_db" {
		return nil, errors.New("invalid Session database configuration")
	}
	cfg.MaxConns = int32(size)
	cfg.MaxConnIdleTime = 5 * time.Minute
	cfg.ConnConfig.RuntimeParams["application_name"] = "session"
	cfg.ConnConfig.ConnectTimeout = 4 * time.Second
	cfg.AfterConnect = verifyAccess
	if diagnostics {
		measurePool(cfg)
	}
	return cfg, nil
}

func (db database) transaction(ctx context.Context, opts pgx.TxOptions, t timings, prefix string, fn func(pgx.Tx) error) error {
	start := t.start()
	var trace acquireTrace
	acquireCtx := ctx
	if t != nil {
		acquireCtx = context.WithValue(ctx, traceKey{}, &trace)
	}
	conn, err := db.pool.Acquire(acquireCtx)
	t.observe(prefix+"acquire", start)
	if err != nil {
		return err
	}
	defer conn.Release()
	if t != nil {
		trace.record(t, prefix)
	}
	start = t.start()
	tx, err := conn.BeginTx(ctx, opts)
	t.observe(prefix+"begin", start)
	if err != nil {
		return err
	}
	defer tx.Rollback(ctx)
	if err = fn(tx); err != nil {
		return err
	}
	start = t.start()
	err = tx.Commit(ctx)
	t.observe(prefix+"commit", start)
	return err
}

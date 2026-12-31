package worker

import (
	"bytes"
	"context"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"simplechat/notifications/internal/core"
	"simplechat/notifications/internal/push"
)

func testDB(t *testing.T, shared bool) *core.Service {
	t.Helper()
	dsn := os.Getenv("SIMPLECHAT_TEST_NOTIFICATIONS_DSN")
	if dsn == "" {
		t.Skip("set SIMPLECHAT_TEST_NOTIFICATIONS_DSN for PostgreSQL tests")
	}
	cfg, err := pgxpool.ParseConfig(dsn)
	if err != nil {
		t.Fatal("invalid test DSN")
	}
	files, err := filepath.Glob("../../../migrations/services/notifications/*.sql")
	if err != nil || len(files) < 6 {
		t.Fatal("missing Notifications migrations")
	}
	var ddl strings.Builder
	for _, file := range files {
		data, err := os.ReadFile(file)
		if err != nil {
			t.Fatal(err)
		}
		ddl.Write(data)
		ddl.WriteByte('\n')
	}
	if shared {
		// pg_temp is connection-local. Give both connections in concurrency
		// tests the same freshly-created schema.
		schema := pgx.Identifier{"notifications_test_" + uuid.NewString()}.Sanitize()
		cfg.MaxConns = 2
		cfg.ConnConfig.RuntimeParams["search_path"] = schema
		admin, err := pgx.ConnectConfig(t.Context(), cfg.ConnConfig)
		if err != nil {
			t.Fatal("test connection failed")
		}
		t.Cleanup(func() { admin.Close(context.Background()) })
		if _, err := admin.Exec(t.Context(), "CREATE SCHEMA "+schema); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() {
			if _, err := admin.Exec(context.Background(), "DROP SCHEMA "+schema+" CASCADE"); err != nil {
				t.Error(err)
			}
		})
		if _, err := admin.Exec(t.Context(), ddl.String()); err != nil {
			t.Fatal(err)
		}
	} else {
		cfg.MaxConns = 1
		sql := "SET search_path=pg_temp;\n" + strings.ReplaceAll(ddl.String(), "CREATE TABLE ", "CREATE TEMP TABLE ")
		cfg.AfterConnect = func(ctx context.Context, c *pgx.Conn) error { _, err := c.Exec(ctx, sql); return err }
	}
	s := newService(t)
	s.DB, err = pgxpool.NewWithConfig(t.Context(), cfg)
	if err != nil {
		t.Fatal("creating test pool")
	}
	return s
}

func execSQL(t *testing.T, s *core.Service, query string, args ...any) {
	t.Helper()
	if _, err := s.DB.Exec(t.Context(), query, args...); err != nil {
		t.Fatal(err)
	}
}

func count(t *testing.T, s *core.Service, from string, want int) {
	t.Helper()
	var got int
	if err := s.DB.QueryRow(t.Context(), "SELECT count(*) FROM "+from).Scan(&got); err != nil {
		t.Fatal(err)
	}
	if got != want {
		t.Fatalf("%s: expected %d rows, got %d", from, want, got)
	}
}

func register(t *testing.T, s *core.Service, channel string) (uuid.UUID, uuid.UUID) {
	t.Helper()
	id, sid := uuid.New(), uuid.New()
	sealed := s.Seal(bytes.Repeat([]byte{1}, 32), id[:])
	if channel == "web" {
		sealed = s.Seal(subscription(t).Encode(), append([]byte("web:"), id[:]...))
		execSQL(t, s, "INSERT INTO web_push_state VALUES ($1,'initial')", sid)
	}
	execSQL(t, s, `INSERT INTO push_devices (id,account_id,session_id,digest,ciphertext,channel,web_mode,web_key_id,bound_at)
        VALUES ($1,gen_random_uuid(),$2,uuid_send(gen_random_uuid()),$3,$4::text,
        CASE WHEN $4='web' THEN 'hidden' END,CASE WHEN $4='web' THEN 'active' END,now()-interval '2 days')`, id, sid, sealed, channel)
	enqueue(t, s, id)
	return id, sid
}

func enqueue(t *testing.T, s *core.Service, id uuid.UUID) uuid.UUID {
	t.Helper()
	job := uuid.New()
	execSQL(t, s, `INSERT INTO push_jobs(id,device_id,message_id,membership_id)
        VALUES($1,$2,gen_random_uuid(),gen_random_uuid())`, job, id)
	return job
}

func takeOne(t *testing.T, s *core.Service, channel string) lease {
	t.Helper()
	l, err := claim(t.Context(), s, channel)
	if err != nil || l == nil || l.id == uuid.Nil || l.attempt < 1 {
		t.Fatal("expected live lease", err)
	}
	return *l
}

func TestPostgresClaimSkipsLockedJob(t *testing.T) {
	s := testDB(t, true)
	id, _ := register(t, s, "apns")
	execSQL(t, s, `UPDATE push_jobs SET available_at=now()-interval '1 hour'`)
	second := enqueue(t, s, id)
	tx, err := s.DB.Begin(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback(context.Background())
	var first uuid.UUID
	if err := tx.QueryRow(t.Context(), `SELECT id FROM push_jobs ORDER BY available_at LIMIT 1 FOR UPDATE`).Scan(&first); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(t.Context(), 2*time.Second)
	defer cancel()
	got, err := claim(ctx, s, "apns")
	if err != nil || got == nil || got.job != second || got.attempt != 1 {
		t.Fatal("blocked on reserved job", err)
	}
	if err := tx.Rollback(t.Context()); err != nil {
		t.Fatal(err)
	}
	if l := takeOne(t, s, "apns"); l.job != first {
		t.Fatal("did not claim unlocked job")
	}
	if l, err := claim(ctx, s, "apns"); err != nil || l != nil {
		t.Fatal("double claim", err)
	}
}

func TestPostgresClaimExhaustionAndRetry(t *testing.T) {
	s := testDB(t, false)
	ctx := t.Context()
	id, _ := register(t, s, "apns")
	execSQL(t, s, `UPDATE push_jobs SET attempts=5,lease=gen_random_uuid(),available_at=now()-interval '1 hour'`)
	next := enqueue(t, s, id)
	if l, err := claim(ctx, s, "web"); err != nil || l != nil {
		t.Fatal("wrong channel", err)
	}
	l := takeOne(t, s, "apns")
	if l.job != next || l.attempt != 1 {
		t.Fatal("wrong eligible job")
	}
	count(t, s, "push_jobs WHERE lease IS NULL AND failed_at IS NOT NULL AND last_error='lease_expired'", 1)
	out := push.Outcome{Error: "transport", Retry: true}
	if result, err := l.finish(ctx, s, out, nil); err != nil || result != "retry" {
		t.Fatal(result, err)
	}
	count(t, s, `push_jobs WHERE lease IS NULL AND failed_at IS NULL AND available_at>now() AND last_error='transport'`, 1)
	execSQL(t, s, `UPDATE push_jobs SET created_at=now()-interval '24 hours'+interval '5 seconds',available_at=now() WHERE id=$1`, next)
	l = takeOne(t, s, "apns")
	row, err := l.read(ctx, s)
	if err != nil || row == nil || l.attempt != 2 {
		t.Fatal("failed to reclaim", err)
	}
	if result, err := l.finish(ctx, s, out, &destination{candidate: row}); err != nil || result != "failed" {
		t.Fatal("retry would outlive job", result, err)
	}
	count(t, s, "push_jobs WHERE failed_at IS NOT NULL", 2)
}

func TestPostgresLateProviderResponse(t *testing.T) {
	for _, ch := range []string{"apns", "web"} {
		t.Run(ch, func(t *testing.T) {
			s := testDB(t, false)
			ctx := t.Context()
			id, _ := register(t, s, ch)
			first := takeOne(t, s, ch)
			row, err := first.read(ctx, s)
			if err != nil || row == nil {
				t.Fatal(err)
			}
			invalid := push.Outcome{Invalid: true, Error: "invalid_token"}
			finish := func(l lease, out push.Outcome) {
				t.Helper()
				if _, err := l.finish(ctx, s, out, &destination{candidate: row}); err != nil {
					t.Fatal(err)
				}
			}
			execSQL(t, s, "UPDATE push_jobs SET available_at=now()")
			finish(first, invalid)
			second := takeOne(t, s, ch)
			finish(first, push.Outcome{})
			finish(first, invalid)
			count(t, s, "push_jobs WHERE attempts=2 AND lease IS NOT NULL", 1)
			count(t, s, "push_devices", 1)
			if ch == "web" {
				execSQL(t, s, "UPDATE web_push_state SET revision='new'")
			} else {
				execSQL(t, s, `UPDATE push_devices SET registered_at=registered_at+interval '1 second'`)
			}
			finish(second, invalid)
			count(t, s, "push_devices", 1)
			count(t, s, "push_jobs", 0)
			enqueue(t, s, id)
			live := takeOne(t, s, ch)
			row, err = live.read(ctx, s)
			if err != nil || row == nil {
				t.Fatal(err)
			}
			finish(live, invalid)
			count(t, s, "push_devices", 0)
			count(t, s, "push_jobs", 0)
			if ch == "web" {
				count(t, s, "web_push_state WHERE revision<>'new'", 1)
			}
		})
	}
}

func TestPostgresInvalidationWaitsForDeviceBeforeCheckingLease(t *testing.T) {
	s := testDB(t, true)
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	device, _ := register(t, s, "apns")
	l := takeOne(t, s, "apns")
	row, err := l.read(ctx, s)
	if err != nil || row == nil {
		t.Fatal("missing destination", err)
	}
	tx, err := s.DB.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback(context.Background())
	if _, err := tx.Exec(ctx, "SELECT id FROM push_devices WHERE id=$1 FOR UPDATE", device); err != nil {
		t.Fatal(err)
	}
	done := make(chan error, 1)
	go func() {
		_, err := l.finish(ctx, s, push.Outcome{Invalid: true, Error: "invalid_token"}, &destination{candidate: row})
		done <- err
	}()
	// Wait for the actual lock conflict so scheduling cannot hide the race.
	for {
		var blocked bool
		err := tx.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM pg_locks
			WHERE NOT granted AND pg_backend_pid()=ANY(pg_blocking_pids(pid)))`).Scan(&blocked)
		if err != nil {
			t.Fatal("invalidation did not wait for the device", err)
		}
		if blocked {
			break
		}
		time.Sleep(5 * time.Millisecond)
	}
	// The original lease expires and a new claimant reserves the job while
	// the stale response is still waiting for the device registration.
	if _, err := tx.Exec(ctx, "UPDATE push_jobs SET available_at=now() WHERE id=$1", l.job); err != nil {
		t.Fatal(err)
	}
	if result, err := tx.Exec(ctx, take, "apns", maxAttempts); err != nil || result.RowsAffected() != 1 {
		t.Fatal("could not reclaim job", err)
	}
	if err := tx.Commit(ctx); err != nil {
		t.Fatal(err)
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	count(t, s, "push_devices", 1)
	count(t, s, "push_jobs WHERE attempts=2 AND lease IS NOT NULL", 1)
}

func TestPostgresPrunePages(t *testing.T) {
	s := testDB(t, false)
	ctx := t.Context()
	active, _ := register(t, s, "apns")
	execSQL(t, s, `UPDATE push_jobs SET created_at=now()-interval '25 hours'`)
	enqueue(t, s, active)
	_, inactive := register(t, s, "web")
	execSQL(t, s, `INSERT INTO call_activities(id,account_id,session_id,room_id,endpoint_id,seat_id,version,digest,ciphertext,expires_at)
        SELECT gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),1,uuid_send(gen_random_uuid()),'x',now()+delay
        FROM (VALUES (interval '-2 hours'), (interval '2 hours')) AS v(delay)`)
	execSQL(t, s, `INSERT INTO voip_devices (id,account_id,session_id,secret_digest)
        SELECT gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),'x' FROM generate_series(1,256)`)
	var pages atomic.Int32
	mockOwners(t, s, func(path string, body map[string]any) any {
		if path != "inactive" {
			t.Error("wrong cleanup query")
		}
		ids := body["sessions"].([]any)
		if len(ids) > 256 {
			t.Error("oversized page")
		}
		if body["client"] == "ios" {
			pages.Add(1)
			return []uuid.UUID{} // keep foreground-only credentials
		}
		return []uuid.UUID{inactive}
	})
	if err := observe(ctx, s); err != nil {
		t.Fatal(err)
	}
	if err := prune(ctx, s); err != nil {
		t.Fatal(err)
	}
	if pages.Load() != 2 {
		t.Fatal("failed to paginate sessions")
	}
	count(t, s, "push_devices WHERE channel='apns'", 1)
	count(t, s, "push_jobs", 1)
	count(t, s, "voip_devices", 256)
	count(t, s, "web_push_state", 0)
	count(t, s, "call_activities", 1)
}

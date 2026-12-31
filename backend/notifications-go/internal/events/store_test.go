package events

import (
	"bytes"
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/twmb/franz-go/pkg/kgo"

	"simplechat/notifications/internal/core"
)

func testStore(t *testing.T) *core.Service {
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
	ddl.WriteString("SET search_path = pg_temp;\n")
	for _, f := range files {
		sql, err := os.ReadFile(f)
		if err != nil {
			t.Fatal(err)
		}
		ddl.WriteString(strings.ReplaceAll(string(sql), "CREATE TABLE ", "CREATE TEMP TABLE "))
		ddl.WriteByte('\n')
	}
	cfg.MaxConns = 1
	cfg.AfterConnect = func(ctx context.Context, c *pgx.Conn) error {
		_, err := c.Exec(ctx, ddl.String())
		return err
	}
	db, err := pgxpool.NewWithConfig(t.Context(), cfg)
	if err != nil {
		t.Fatal("creating test pool")
	}
	t.Cleanup(db.Close)
	return &core.Service{DB: db, DLQKey: make([]byte, 32)}
}

func sample(t *testing.T, account uuid.UUID, kind string, payload map[string]any) *kgo.Record {
	t.Helper()
	topic := commands
	if kind == "session.revoked" || kind == "profile.changed" || kind == "user.changed" {
		topic = identity
	}
	raw, err := json.Marshal(map[string]any{"topic": topic, "event_id": uuid.New(), "key": account, "kind": kind,
		"created_at": time.Now().UTC().Truncate(time.Microsecond), "payload": payload})
	if err != nil {
		t.Fatal(err)
	}
	return &kgo.Record{Topic: topic, Key: []byte(account.String()), Value: raw}
}

func message(t *testing.T, account uuid.UUID) *kgo.Record {
	return sample(t, account, "push.message", map[string]any{"message_id": uuid.New(), "membership_id": uuid.New()})
}

func exec(t *testing.T, s *core.Service, sql string, args ...any) {
	t.Helper()
	if _, err := s.DB.Exec(t.Context(), sql, args...); err != nil {
		t.Fatal(err)
	}
}

func checkCount(t *testing.T, s *core.Service, query string, want int) {
	t.Helper()
	var got int
	if err := s.DB.QueryRow(t.Context(), "SELECT count(*) FROM "+query).Scan(&got); err != nil {
		t.Fatal(err)
	}
	if got != want {
		t.Fatalf("%s: got %d rows, expected %d", query, got, want)
	}
}

func addDevice(t *testing.T, s *core.Service, account uuid.UUID) uuid.UUID {
	t.Helper()
	sid := uuid.New()
	exec(t, s, `INSERT INTO push_devices (id,account_id,session_id,digest,ciphertext,bound_at)
        VALUES(gen_random_uuid(),$1,$2,uuid_send(gen_random_uuid()),'token',now()-interval '48 hours')`, account, sid)
	return sid
}

func TestPostgresAtomicBatchAndIdempotence(t *testing.T) {
	s := testStore(t)
	ctx := t.Context()
	a, b := uuid.New(), uuid.New()
	addDevice(t, s, b)
	records := []*kgo.Record{message(t, a), message(t, b), message(t, b)}
	c := consumer{service: s}
	exec(t, s, `ALTER TABLE push_jobs ADD CONSTRAINT inject_error CHECK(false)`)
	if ok, err := c.batch(ctx, records); ok || err != nil {
		t.Fatal("expected per-record fallback", err)
	}
	checkCount(t, s, "service_inbox", 0)
	checkCount(t, s, "push_jobs", 0)
	exec(t, s, `ALTER TABLE push_jobs DROP CONSTRAINT inject_error`)
	if ok, err := c.batch(ctx, records); !ok || err != nil {
		t.Fatal("message batch", err)
	}
	checkCount(t, s, "service_inbox WHERE consumer='notifications.v1'", 3)
	checkCount(t, s, "push_jobs WHERE message_id IS NOT NULL", 2)
	// The marker must also survive job completion and late registration.
	exec(t, s, "DELETE FROM push_jobs")
	addDevice(t, s, a)
	if ok, err := c.batch(ctx, records); !ok || err != nil {
		t.Fatal("duplicate batch", err)
	}
	checkCount(t, s, "push_jobs", 0)
	record, err := seal(ctx, s.DLQKey, records[0], 3, "handler_failed")
	if err != nil {
		t.Fatal(err)
	}
	var out bytes.Buffer
	if err := inspect(ctx, s, "replay", record, &out); err != nil {
		t.Fatal(err)
	}
	checkCount(t, s, "push_jobs", 0)
}

func TestPostgresDevicePolicyAndRevocation(t *testing.T) {
	s := testStore(t)
	ctx := t.Context()
	a := uuid.New()
	sid := addDevice(t, s, a)
	addDevice(t, s, a)
	exec(t, s, `UPDATE push_devices SET preview_version=1 WHERE session_id=$1`, sid)
	web := addDevice(t, s, a)
	exec(t, s, `UPDATE push_devices SET channel='web',web_key_id='key',web_mode='hidden',
        web_message_since=now()+interval '1 hour',web_membership_since=now()-interval '1 hour'
        WHERE session_id=$1`, web)
	exec(t, s, `INSERT INTO voip_devices (id,account_id,session_id,secret_digest) VALUES(gen_random_uuid(),$1,$2,'x')`, a, sid)
	exec(t, s, `INSERT INTO web_push_state VALUES ($1,'rev')`, sid)
	exec(t, s, `INSERT INTO call_activities(id,account_id,session_id,room_id,endpoint_id,seat_id,version,digest,ciphertext,expires_at)
        VALUES (gen_random_uuid(),$1,$2,gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),1,'x','y',now())`, a, sid)
	start := time.Now().Add(-time.Hour)
	s.Policy.EnabledSince = &start
	c := consumer{service: s, broker: &fakeBroker{}}
	for _, r := range []*kgo.Record{
		message(t, a),
		sample(t, a, "push.membership", map[string]any{"membership_id": uuid.New(), "membership_seq": "42"}),
		sample(t, a, "push.security", map[string]any{"security_event_id": 9007199254740993}),
		sample(t, a, "profile.changed", map[string]any{}),
	} {
		if err := c.deliver(ctx, r); err != nil {
			t.Fatal(err)
		}
	}
	checkCount(t, s, "push_jobs WHERE message_id IS NOT NULL", 2)
	checkCount(t, s, "push_jobs WHERE event_id=9007199254740993", 2)
	checkCount(t, s, "push_jobs WHERE membership_seq=42", 2)
	checkCount(t, s, "service_inbox", 4)
	if err := c.deliver(ctx, sample(t, a, "session.revoked", map[string]any{"session_id": sid})); err != nil {
		t.Fatal(err)
	}
	checkCount(t, s, "push_jobs", 3)
	checkCount(t, s, "push_devices", 2)
	for _, table := range []string{"voip_devices", "web_push_state", "call_activities"} {
		checkCount(t, s, table, 0)
	}
	expired, err := decode(message(t, a))
	if err != nil {
		t.Fatal(err)
	}
	*expired.Created = time.Now().Add(-25 * time.Hour)
	if err := accept(ctx, s, expired); err != nil {
		t.Fatal(err)
	}
	checkCount(t, s, "push_jobs", 3)
	checkCount(t, s, "service_inbox", 6)
}

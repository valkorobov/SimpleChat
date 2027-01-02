package events

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/twmb/franz-go/pkg/kgo"

	"simplechat/media/internal/jobs"
)

// A one-connection pool also catches any transaction held across Execute.
// The actual migration is installed only in the connection's temporary schema.
func temporaryService(t *testing.T) *Service {
	t.Helper()
	dsn := os.Getenv("SIMPLECHAT_TEST_MEDIA_DSN")
	if dsn == "" {
		t.Skip("set SIMPLECHAT_TEST_MEDIA_DSN to exercise the durable queue")
	}
	cfg, err := pgxpool.ParseConfig(dsn)
	if err != nil {
		t.Fatal("invalid Media test DSN")
	}
	schema, err := os.ReadFile("../../../migrations/services/media/0001_initial.sql")
	if err != nil {
		t.Fatal(err)
	}
	cfg.MaxConns = 1
	cfg.AfterConnect = func(ctx context.Context, c *pgx.Conn) error {
		_, err := c.Exec(ctx, "SET search_path=pg_temp;\n"+strings.ReplaceAll(string(schema), "CREATE TABLE ", "CREATE TEMP TABLE "))
		return err
	}
	db, err := pgxpool.NewWithConfig(t.Context(), cfg)
	if err != nil {
		t.Fatal("create temporary store")
	}
	t.Cleanup(db.Close)
	if err = db.Ping(t.Context()); err != nil {
		t.Fatal("migrate temporary store", err)
	}
	return &Service{DB: db, DLQKey: make([]byte, 32), ready: make(jobs.Signal, 1), published: make(jobs.Signal, 1)}
}

func assertDB(t *testing.T, s *Service, query string, args ...any) {
	t.Helper()
	var ok bool
	if err := s.DB.QueryRow(t.Context(), query, args...).Scan(&ok); err != nil || !ok {
		t.Fatalf("condition %s failed: %v", query, err)
	}
}

func executeOnce(t *testing.T, s *Service, fn jobs.Execute) {
	t.Helper()
	ctx, stop := context.WithTimeout(t.Context(), 3*time.Second)
	defer stop()
	called := false
	q := s.queue()
	q.Execute = func(ctx context.Context, key, kind string, payload json.RawMessage) (string, json.RawMessage, error) {
		called = true
		defer stop()
		return fn(ctx, key, kind, payload)
	}
	q.Run(ctx)
	if !called {
		t.Fatal("expected a runnable job")
	}
}

func deleteResult(ctx context.Context, key, kind string, payload json.RawMessage) (string, json.RawMessage, error) {
	if kind != "media.delete" {
		return "", nil, errors.New("unexpected command")
	}
	return "media.deleted", payload, nil
}

type lostOffset struct{ *fakeBroker }

func (b lostOffset) CommitRecords(context.Context, ...*kgo.Record) error {
	return errors.New("lost offset acknowledgement")
}

func TestPostgresWakeOnlyAfterSuccessfulCommit(t *testing.T) {
	s := temporaryService(t)
	ctx := t.Context()
	q := s.queue()
	id, asset := uuid.New(), uuid.New()
	payload := deletePayload(uuid.New(), false, true)
	// Force failure at COMMIT, after both the inbox and queue writes succeeded.
	if _, err := s.DB.Exec(ctx, `
		CREATE TEMP TABLE allowed_assets(id uuid PRIMARY KEY);
		ALTER TABLE media_jobs ADD FOREIGN KEY (id) REFERENCES allowed_assets
		DEFERRABLE INITIALLY DEFERRED`); err != nil {
		t.Fatal(err)
	}
	if err := q.Accept(ctx, id, asset, "media.delete", payload); err == nil || len(q.Ready) != 0 {
		t.Fatal("rolled-back job woke the worker")
	}
	assertDB(t, s, "SELECT NOT EXISTS(SELECT FROM service_inbox) AND NOT EXISTS(SELECT FROM media_jobs)")
	if _, err := s.DB.Exec(ctx, "INSERT INTO allowed_assets VALUES ($1)", asset); err != nil {
		t.Fatal(err)
	}
	if err := q.Accept(ctx, id, asset, "media.delete", payload); err != nil || len(q.Ready) != 1 {
		t.Fatal("retry after rollback did not wake the worker", err)
	}
	q.Ready.Clear()
	if err := q.Accept(ctx, uuid.New(), asset, "media.delete", payload); err != nil || len(q.Ready) != 0 {
		t.Fatal("reissued pending job woke the worker", err)
	}
}

func TestPostgresDuplicateCommitReplayAndOutbox(t *testing.T) {
	ctx := t.Context()
	s := temporaryService(t)
	broker := &fakeBroker{}
	id, upload := uuid.New(), uuid.New()
	r := command(t, id, upload)
	const traceparent = "00-11111111111111111111111111111111-2222222222222222-01"
	r.Headers = []kgo.RecordHeader{{Key: "traceparent", Value: []byte(traceparent)}}
	c := consumer{service: s, broker: lostOffset{broker}}
	if c.partition(ctx, []*kgo.Record{r}) == nil || len(s.ready) != 1 {
		t.Fatal("expected lost offset after commit")
	}
	assertDB(t, s, `SELECT count(*)=1 FROM media_jobs j JOIN service_inbox i ON i.xmin=j.xmin
        WHERE j.traceparent=$1 AND j.id=$2 AND i.consumer='media'`, traceparent, id)
	s.ready.Clear()
	c.broker = broker
	if err := c.partition(ctx, []*kgo.Record{r}); err != nil || len(s.ready) != 0 || len(broker.commits) != 1 {
		t.Fatal("duplicate execution", err)
	}
	executeOnce(t, s, deleteResult)
	assertDB(t, s, `SELECT count(*)=1 FROM media_jobs j JOIN service_outbox o ON j.xmin=o.xmin
        WHERE o.topic='media.events.v1' AND j.kind='media.deleted' AND j.id=o.key AND j.lease IS NULL
        AND j.available_at IS NULL AND j.payload=o.payload AND o.traceparent=$1`, traceparent)
	if len(s.published) != 1 {
		t.Fatal("no publication signal")
	}
	// New command ID for the same upload returns the cached result. A new
	// consumer offset with a duplicate event ID still has no effect.
	replay := command(t, id, upload)
	if err := c.partition(ctx, []*kgo.Record{r, replay}); err != nil || len(s.ready) != 0 {
		t.Fatal("replay", err)
	}
	assertDB(t, s, `SELECT count(*)=2 FROM service_outbox`)
	broker.unavailable = true
	if n, err := publishBatch(ctx, s.DB, broker); err == nil || n != 0 {
		t.Fatal("unconfirmed batch acknowledged")
	}
	assertDB(t, s, `SELECT count(*)=2 FROM service_outbox`)
	broker.unavailable = false
	if n, err := publishBatch(ctx, s.DB, broker); err != nil || n != 2 {
		t.Fatal("outbox not retried", n, err)
	}
	if n, err := publishBatch(ctx, s.DB, broker); err != nil || n != 0 {
		t.Fatal("empty outbox", n, err)
	}
	if len(broker.letters) != 4 {
		t.Fatal("wrong number of sends")
	}
	for i, r := range broker.letters[:2] {
		var e event
		if !bytes.Equal(r.Value, broker.letters[2+i].Value) || json.Unmarshal(r.Value, &e) != nil || e.Topic != jobs.Results || *e.Key != id ||
			e.Kind != "media.deleted" || e.Created == nil || r.Topic != jobs.Results || string(r.Key) != id.String() {
			t.Fatal("incorrect wire result or changed event ID")
		}
	}
	if len(broker.letters[0].Headers) != 1 || string(broker.letters[0].Headers[0].Value) != traceparent {
		t.Fatal("lost traceparent")
	}
	assertDB(t, s, `SELECT count(*)=0 FROM service_outbox`)
}

func TestPostgresHandlerFailureAndCLIReplay(t *testing.T) {
	s := temporaryService(t)
	b := &fakeBroker{}
	c := consumer{service: s, broker: b}
	ctx := t.Context()
	id := uuid.New()
	r := command(t, id, uuid.New())
	conflict := command(t, id, uuid.New())
	if err := c.partition(ctx, []*kgo.Record{r, conflict}); err != nil || len(b.commits) != 1 || b.commits[0] != conflict || len(b.letters) != 1 {
		t.Fatal("expected one DLQ record and a single contiguous commit", err)
	}
	source, _, err := openLetter(s.DLQKey, b.letters[0])
	if err != nil || source.Attempts != 3 || source.Reason != "handler_failed" {
		t.Fatal("wrong retry policy", source, err)
	}
	assertDB(t, s, `SELECT count(*)=1 FROM service_inbox`)
	letter, err := seal(ctx, s.DLQKey, command(t, uuid.New(), uuid.New()), 3, "handler_failed")
	if err != nil {
		t.Fatal(err)
	}
	for range 2 {
		if err := inspect(ctx, s, "replay", letter, io.Discard); err != nil {
			t.Fatal(err)
		}
	}
	assertDB(t, s, `SELECT count(*)=2 FROM service_inbox`)
	assertDB(t, s, `SELECT count(*)=2 FROM media_jobs`)
}

func TestPostgresTransientFailureAndCancellation(t *testing.T) {
	s := temporaryService(t)
	q := s.queue()
	id, upload := uuid.New(), uuid.New()
	cmd := sample(t, id, "media.process", map[string]any{"kind": "file", "size": 42, "suffix": "", "mime": "text/plain", "upload_id": upload})
	e, err := decode(cmd)
	if err != nil {
		t.Fatal(err)
	}
	if err := accept(t.Context(), s, e); err != nil {
		t.Fatal(err)
	}
	executeOnce(t, s, func(ctx context.Context, key, kind string, payload json.RawMessage) (string, json.RawMessage, error) {
		assertDB(t, s, `SELECT lease IS NOT NULL AND available_at BETWEEN now()+interval '14 minutes' AND now()+interval '15 minutes' FROM media_jobs`)
		return "", nil, errors.New("scanner unavailable")
	})
	assertDB(t, s, `SELECT lease IS NULL AND available_at BETWEEN now()+interval '25 seconds' AND now()+interval '30 seconds' FROM media_jobs`)
	assertDB(t, s, `SELECT count(*)=0 FROM service_outbox`)
	if _, err := s.DB.Exec(t.Context(), `UPDATE media_jobs SET available_at=now()`); err != nil {
		t.Fatal(err)
	}
	executeOnce(t, s, func(ctx context.Context, key, kind string, payload json.RawMessage) (string, json.RawMessage, error) {
		if err := q.Accept(ctx, uuid.New(), id, "media.delete", deletePayload(upload, true, false)); err != nil {
			t.Fatal(err)
		}
		if len(q.Ready) != 0 {
			t.Fatal("leased delete must not wake another worker")
		}
		return "media.ready", payload, nil
	})
	assertDB(t, s, `SELECT lease IS NULL AND available_at <= now() AND kind='media.delete' FROM media_jobs`)
	assertDB(t, s, `SELECT count(*)=0 FROM service_outbox`)
	executeOnce(t, s, deleteResult)
	if err := q.Accept(t.Context(), uuid.New(), id, "media.delete", deletePayload(upload, false, true)); err != nil {
		t.Fatal(err)
	}
	executeOnce(t, s, deleteResult)
	assertDB(t, s, `SELECT payload @> '{"private":true,"incoming":true}' FROM media_jobs`)
}

func deletePayload(upload uuid.UUID, private, incoming bool) json.RawMessage {
	raw, _ := json.Marshal(map[string]any{"upload_id": upload, "private": private, "incoming": incoming})
	return raw
}

func TestPostgresLateDecoderAfterLeaseExpiry(t *testing.T) {
	for _, inFlight := range []bool{false, true} {
		s := temporaryService(t)
		q := s.queue()
		id, upload := uuid.New(), uuid.New()
		raw, _ := json.Marshal(map[string]any{"size": 12, "preview": false, "source_id": uuid.New(), "upload_id": upload})
		if err := q.Accept(t.Context(), uuid.New(), id, "media.copy", raw); err != nil {
			t.Fatal(err)
		}
		executeOnce(t, s, func(ctx context.Context, key, kind string, payload json.RawMessage) (string, json.RawMessage, error) {
			if err := q.Accept(ctx, uuid.New(), id, "media.delete", deletePayload(upload, true, false)); err != nil {
				t.Fatal(err)
			}
			// Another worker took the expired lease and already removed the
			// object. It either completed or is still deleting the input.
			if _, err := s.DB.Exec(ctx, `UPDATE media_jobs SET available_at=now()-interval '1 second'`); err != nil {
				t.Fatal(err)
			}
			if inFlight {
				executeOnce(t, s, func(context.Context, string, string, json.RawMessage) (string, json.RawMessage, error) {
					// Simulate process death before completion by saving a
					// fresh lease while the first decoder is still running.
					if _, err := s.DB.Exec(ctx, `UPDATE media_jobs SET lease=gen_random_uuid()`); err != nil {
						t.Fatal(err)
					}
					return "", nil, context.Canceled
				})
			} else {
				executeOnce(t, s, deleteResult)
			}
			return "media.copied", payload, nil
		})
		if inFlight {
			assertDB(t, s, `SELECT kind='media.delete' AND lease IS NOT NULL AND payload ? '_cleanup_after' FROM media_jobs`)
			if err := q.Accept(t.Context(), uuid.New(), id, "media.delete", deletePayload(upload, false, true)); err != nil {
				t.Fatal(err)
			}
			assertDB(t, s, `SELECT payload ? '_cleanup_after' AND payload @> '{"incoming":true,"private":true}' FROM media_jobs`)
			if _, err := s.DB.Exec(t.Context(), `UPDATE media_jobs SET available_at=now()`); err != nil {
				t.Fatal(err)
			}
		} else {
			assertDB(t, s, `SELECT kind='media.delete' AND lease IS NULL AND available_at<=now() FROM media_jobs`)
		}
		executeOnce(t, s, deleteResult)
		assertDB(t, s, `SELECT kind='media.deleted' AND lease IS NULL AND available_at IS NULL FROM media_jobs`)
		assertDB(t, s, `SELECT bool_and(kind='media.deleted' AND NOT payload ? '_cleanup_after') FROM service_outbox`)
	}
}

package events

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/twmb/franz-go/pkg/kgo"

	"simplechat/profile/internal/core"
)

// Each test sees only temporary tables, populated by the actual migrations.
func testStore(t *testing.T, lookup http.HandlerFunc) *core.Service {
	t.Helper()
	dsn := os.Getenv("SIMPLECHAT_TEST_PROFILE_DSN")
	if dsn == "" {
		t.Skip("set SIMPLECHAT_TEST_PROFILE_DSN for PostgreSQL tests")
	}
	cfg, err := pgxpool.ParseConfig(dsn)
	if err != nil {
		t.Fatal("invalid Profile test DSN")
	}
	files, err := filepath.Glob("../../../migrations/services/profile/*.sql")
	if err != nil || len(files) < 2 {
		t.Fatal("missing Profile migrations")
	}
	var ddl strings.Builder
	ddl.WriteString("SET search_path = pg_temp;\n")
	for _, file := range files {
		sql, err := os.ReadFile(file)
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
	if lookup == nil {
		lookup = func(w http.ResponseWriter, r *http.Request) {
			t.Error("unexpected Identity request")
			w.WriteHeader(500)
		}
	}
	server := httptest.NewServer(lookup)
	t.Cleanup(server.Close)
	t.Setenv("SIMPLECHAT_IDENTITY_URL", server.URL)
	t.Setenv("SIMPLECHAT_PROFILE_RPC_KEY", strings.Repeat("x", 32))
	t.Setenv("SIMPLECHAT_SESSION_OWNER", "identity")
	s, err := core.NewService(nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(s.Close)
	s.DLQKey = make([]byte, 32)
	s.DB, err = pgxpool.NewWithConfig(t.Context(), cfg)
	if err != nil {
		t.Fatal("creating temporary Profile store")
	}
	if err = s.DB.Ping(t.Context()); err != nil {
		t.Fatal("initializing temporary Profile store", err)
	}
	return s
}

func assertClaims(t *testing.T, s *core.Service, want int) {
	t.Helper()
	var got int
	if err := s.DB.QueryRow(t.Context(), "SELECT count(*) FROM service_inbox WHERE consumer=$1", group).Scan(&got); err != nil || got != want {
		t.Fatalf("got %d claimed events, expected %d, error %v", got, want, err)
	}
}

type rejectingBroker struct {
	*fakeBroker
	onCommit func(context.Context, ...*kgo.Record) error
}

func (b rejectingBroker) CommitRecords(ctx context.Context, records ...*kgo.Record) error {
	return b.onCommit(ctx, records...)
}

func TestPostgresRedeliveryAfterOffsetCommitFailure(t *testing.T) {
	s := testStore(t, nil)
	record := update(t, uuid.New(), "alice", 3)
	record.Partition, record.Offset = 2, 17
	e, err := decode(record)
	if err != nil {
		t.Fatal(err)
	}
	// Both inserts must already be visible in the same committed transaction
	// when the consumer first attempts to acknowledge the Kafka offset.
	committedVersion := func(ctx context.Context) string {
		t.Helper()
		var xmin string
		err := s.DB.QueryRow(ctx, `
			SELECT p.xmin::text FROM public_profiles p
			JOIN service_inbox i ON i.xmin = p.xmin
			WHERE i.consumer=$1 AND i.event_id=$2 AND p.account_id=$3
			    AND p.username='alice' AND p.profile_version=3
			    AND (SELECT count(*) FROM public_profiles)=1
			    AND (SELECT count(*) FROM service_inbox)=1`, group, *e.ID, *e.Account).Scan(&xmin)
		if err != nil {
			t.Fatal("expected one committed profile and inbox marker", err)
		}
		return xmin
	}
	rejected := errors.New("offset commit rejected")
	var original string
	failed := rejectingBroker{&fakeBroker{}, func(ctx context.Context, records ...*kgo.Record) error {
		if original != "" || len(records) != 1 || records[0] != record {
			t.Fatal("unexpected offset commit attempt")
		}
		original = committedVersion(ctx)
		return rejected
	}}
	first := consumer{service: s, broker: failed}
	if err := first.partition(t.Context(), []*kgo.Record{record}); !errors.Is(err, rejected) ||
		len(failed.letters) != 0 || len(failed.commits) != 0 {
		t.Fatal("lost the offset failure or quarantined a valid event", err)
	}

	// Rejoin from the old offset. An UPDATE, even with identical fields,
	// would create a new tuple with a different xmin.
	next := &fakeBroker{}
	restarted := consumer{service: s, broker: next}
	if err := restarted.partition(t.Context(), []*kgo.Record{record}); err != nil ||
		len(next.letters) != 0 || len(next.commits) != 1 || next.commits[0] != record {
		t.Fatal("redelivered event was not acknowledged exactly once", err)
	}
	if committedVersion(t.Context()) != original {
		t.Fatal("redelivery rewrote the committed profile or inbox marker")
	}
}

func TestPostgresOwnershipDedupAndRollback(t *testing.T) {
	s := testStore(t, nil)
	b := &fakeBroker{}
	c := consumer{service: s, broker: b}
	alice, bob := uuid.New(), uuid.New()
	first := update(t, alice, "first", 2)
	second := update(t, bob, "first", 4)
	deliver := func(rows ...*kgo.Record) {
		t.Helper()
		if err := c.partition(t.Context(), rows); err != nil {
			t.Fatal(err)
		}
	}
	// Either order of the two owners' events is legitimate.
	deliver(first, second)
	assertClaims(t, s, 2)
	next := update(t, alice, "other", 3)
	deliver(next, first, second, update(t, alice, "stale", 2), update(t, bob, "stale", 4))
	assertClaims(t, s, 5)
	check := func(want int) {
		t.Helper()
		rows, err := localPage(t.Context(), s.DB, nil)
		if err != nil || len(rows) != want {
			t.Fatal("wrong number of rows", len(rows), err)
		}
		for _, row := range rows {
			if row.AccountID == alice && (row.Version != 3 || row.Username != "other") ||
				row.AccountID == bob && (row.Version != 4 || row.Username != "first") {
				t.Fatal("stale update won")
			}
		}
	}
	check(2)
	deliver(update(t, alice, "lower", 0))
	assertClaims(t, s, 5)
	if len(b.letters) != 1 || len(b.commits) != 3 {
		t.Fatal("invalid row bypassed DLQ")
	}
	source, _, err := openLetter(s.DLQKey, b.letters[0])
	if err != nil || source.Reason != "invalid_record" || source.Attempts != 1 {
		t.Fatal("invalid payload retried or misclassified")
	}

	// A forced statement failure must rollback both the row and its inbox marker.
	if _, err := s.DB.Exec(t.Context(), `ALTER TABLE public_profiles ADD CONSTRAINT temporary_failure CHECK (username <> 'fixed')`); err != nil {
		t.Fatal(err)
	}
	deliver(update(t, alice, "fixed", 4))
	check(2)
	assertClaims(t, s, 5)
	if len(b.letters) != 2 {
		t.Fatal("no letter after bounded retries")
	}
	source, _, err = openLetter(s.DLQKey, b.letters[1])
	if err != nil || source.Reason != "handler_failed" || source.Attempts != 3 {
		t.Fatal("wrong failure policy", err)
	}
	if _, err := s.DB.Exec(t.Context(), "ALTER TABLE public_profiles DROP CONSTRAINT temporary_failure"); err != nil {
		t.Fatal(err)
	}
	for range 2 {
		if err := inspect(t.Context(), s, "replay", b.letters[1], io.Discard); err != nil {
			t.Fatal(err)
		}
	}
	assertClaims(t, s, 6)
	var name string
	if err := s.DB.QueryRow(t.Context(), "SELECT username FROM public_profiles WHERE account_id=$1", alice).Scan(&name); err != nil || name != "fixed" {
		t.Fatal("replay did not repair the missing change")
	}
	// Redelivery after a lost commit response must not reapply a claimed event.
	if _, err := s.DB.Exec(t.Context(), "DELETE FROM public_profiles"); err != nil {
		t.Fatal(err)
	}
	deliver(first, second, next)
	assertClaims(t, s, 6)
	check(0)
}

func TestPostgresLegacyUsesIdentityBeforeClaim(t *testing.T) {
	id := uuid.New()
	row := core.Entry{AccountID: id, Username: "current", DisplayName: "Current name", Version: 4}
	var status atomic.Int32
	var s *core.Service
	s = testStore(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/internal/profiles/lookup" || s.DB.Stat().AcquiredConns() != 0 {
			t.Error("legacy lookup must not keep a transaction open")
		}
		switch status.Load() {
		case 404:
			w.WriteHeader(404)
			io.WriteString(w, `{"code":"profile_not_found"}`)
		case 503:
			w.WriteHeader(503)
		default:
			json.NewEncoder(w).Encode(row)
		}
	})
	b := &fakeBroker{}
	c := consumer{service: s, broker: b}
	legacy := sample(t, id, "profile.changed", map[string]any{"username": "oldname", "display_name": "Old name"})
	status.Store(503)
	if c.partition(t.Context(), []*kgo.Record{legacy}) == nil || len(b.letters) != 0 || len(b.commits) != 0 {
		t.Fatal("Identity outage advanced offset")
	}
	assertClaims(t, s, 0)
	status.Store(404)
	if err := c.partition(t.Context(), []*kgo.Record{legacy}); err != nil || len(b.letters) != 1 || len(b.commits) != 1 {
		t.Fatal("missing legacy owner did not reach DLQ", err)
	}
	assertClaims(t, s, 0)
	status.Store(200)
	if err := inspect(t.Context(), s, "replay", b.letters[0], io.Discard); err != nil {
		t.Fatal(err)
	}
	assertClaims(t, s, 1)
	got, err := localPage(t.Context(), s.DB, nil)
	if err != nil || !slices.Equal(got, []core.Entry{row}) {
		t.Fatal("legacy event wrote stale payload", err)
	}
}

func TestPostgresReconcileDuringChange(t *testing.T) {
	s := testStore(t, nil)
	rows := make([]core.Entry, core.PageSize+1)
	for i := range rows {
		var id uuid.UUID
		id[15] = byte(i + 1)
		rows[i] = core.Entry{AccountID: id, Username: "user", DisplayName: "Алиса", Version: 1}
	}
	page := func(ctx context.Context, after *uuid.UUID) ([]core.Entry, error) {
		i := 0
		for after != nil && i < len(rows) && bytes.Compare(rows[i].AccountID[:], after[:]) <= 0 {
			i++
		}
		return rows[i:min(i+core.PageSize, len(rows))], nil
	}
	broken := errors.New("source interrupted")
	if err := reconcile(t.Context(), s.DB, func(ctx context.Context, after *uuid.UUID) ([]core.Entry, error) {
		if after != nil {
			return nil, broken
		}
		return page(ctx, after)
	}); !errors.Is(err, broken) {
		t.Fatal("did not detect lost source")
	}
	if got, err := localPage(t.Context(), s.DB, nil); err != nil || len(got) != core.PageSize {
		t.Fatal("first page not committed", err)
	}
	if err := reconcile(t.Context(), s.DB, page); err != nil {
		t.Fatal(err)
	}
	// A newer event arriving between exporting and applying a snapshot wins.
	current := rows[0]
	current.Version = 2
	current.Username = "later"
	if err := merge(t.Context(), s.DB, []core.Entry{current}); err != nil {
		t.Fatal(err)
	}
	if err := reconcile(t.Context(), s.DB, page); err == nil {
		t.Fatal("old snapshot overwrote newer event")
	}
	rows[0] = current
	if err := reconcile(t.Context(), s.DB, page); err != nil {
		t.Fatal(err)
	}
	rows = rows[:core.PageSize]
	if err := reconcile(t.Context(), s.DB, page); err == nil {
		t.Fatal("missed extra row after final page")
	}
	assertClaims(t, s, 0)
}

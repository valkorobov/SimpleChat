package cache

import (
	"context"
	"maps"
	"os"
	"strings"
	"testing"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"simplechat/inbox/internal/snapshot"
)

func TestRejectInvalidDSNBeforeConnecting(t *testing.T) {
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	for _, dsn := range []string{
		"postgres://%zz",
		"postgres://sc_inbox:password@localhost/chat_db",
		"postgres://sc_chat:password@localhost/inbox_db",
	} {
		s, err := Open(ctx, dsn)
		if s != nil || err == nil || err.Error() != "invalid Inbox database configuration" {
			t.Fatal("expected configuration rejection without exposing credentials")
		}
	}
}

func TestUnchangedCountsRequireNoConnection(t *testing.T) {
	items := snapshot.Counts{uuid.New(): {ChatID: uuid.New(), Event: 4, Read: 2, Unread: 2}}
	if err := new(Store).Update(t.Context(), uuid.New(), items, maps.Clone(items)); err != nil {
		t.Fatal(err)
	}
}

// Use a dedicated test DSN only. The pool can never resolve inbox_counts
// outside its own session, even during the global maintenance query.
func testStore(t *testing.T) *Store {
	t.Helper()
	dsn := os.Getenv("SIMPLECHAT_TEST_INBOX_DSN")
	if dsn == "" {
		t.Skip("set SIMPLECHAT_TEST_INBOX_DSN to run PostgreSQL tests")
	}
	cfg, err := pgxpool.ParseConfig(dsn)
	if err != nil {
		t.Fatal("invalid test DSN")
	}
	sql, err := os.ReadFile("../../../migrations/services/inbox/0001_initial.sql")
	if err != nil {
		t.Fatal(err)
	}
	ddl := strings.Replace(string(sql), "CREATE TABLE inbox_counts", "CREATE TEMP TABLE inbox_counts", 1)
	cfg.MaxConns = 1
	cfg.AfterConnect = func(ctx context.Context, conn *pgx.Conn) error {
		_, err := conn.Exec(ctx, "SET search_path = pg_temp;\n"+ddl)
		return err
	}
	pool, err := pgxpool.NewWithConfig(t.Context(), cfg)
	if err != nil {
		t.Fatal("opening test pool failed")
	}
	t.Cleanup(pool.Close)
	return &Store{pool: pool}
}

func checkCounts(t *testing.T, s *Store, account uuid.UUID, want snapshot.Counts) {
	t.Helper()
	got, err := s.Read(t.Context(), account)
	if err != nil {
		t.Fatal(err)
	}
	if !maps.Equal(got, want) {
		t.Fatalf("unexpected counts (received %d rows, expected %d)", len(got), len(want))
	}
}

func TestPostgresRejectsStaleUpdatesAndDeletes(t *testing.T) {
	s := testStore(t)
	ctx := t.Context()
	account, other, chat, mid := uuid.New(), uuid.New(), uuid.New(), uuid.New()
	count := func(event, read int64) snapshot.Counts {
		return snapshot.Counts{mid: {ChatID: chat, Event: event, Read: read, Unread: 1}}
	}
	initial, latest := count(9, 2), count(10, 4)
	update := func(previous, current snapshot.Counts) {
		t.Helper()
		if err := s.Update(ctx, account, previous, current); err != nil {
			t.Fatal(err)
		}
	}
	if err := s.Update(ctx, other, nil, initial); err != nil {
		t.Fatal(err)
	}
	checkCounts(t, s, account, nil)
	update(nil, initial)
	update(initial, latest)
	for _, stale := range []snapshot.Counts{initial, count(9, 5), count(11, 3), count(9, 4), count(10, 3)} {
		update(nil, stale)
		update(stale, nil)
		checkCounts(t, s, account, latest)
	}
	rejoined := snapshot.Counts{uuid.New(): {ChatID: chat, Event: 11, Read: 10, Unread: 1}}
	update(latest, rejoined)
	update(latest, nil)
	checkCounts(t, s, account, rejoined)
	checkCounts(t, s, other, initial)
}

func TestPostgresBatchesAreAtomic(t *testing.T) {
	s := testStore(t)
	ctx := t.Context()
	account := uuid.New()
	items := make(snapshot.Counts)
	for i := range 501 {
		items[uuid.New()] = snapshot.Count{ChatID: uuid.New(), Event: int64(i + 10), Read: int64(i), Unread: int64(i % 11)}
	}
	// The sort order places the invalid row in the second batch. The first
	// batch must be rolled back on a cursor-constraint violation.
	bad := maps.Clone(items)
	bad[uuid.MustParse("ffffffff-ffff-ffff-ffff-ffffffffffff")] = snapshot.Count{ChatID: uuid.New(), Unread: 1}
	if err := s.Update(ctx, account, nil, bad); err == nil {
		t.Fatal("expected invalid cursors to fail")
	}
	checkCounts(t, s, account, nil)
	if err := s.Update(ctx, account, nil, items); err != nil {
		t.Fatal(err)
	}
	checkCounts(t, s, account, items)
	if err := s.Update(ctx, account, items, nil); err != nil {
		t.Fatal(err)
	}
	checkCounts(t, s, account, nil)
}

func TestPostgresTTLAndPruning(t *testing.T) {
	s := testStore(t)
	ctx := t.Context()
	account, mid := uuid.New(), uuid.New()
	fresh := snapshot.Counts{mid: {ChatID: uuid.New(), Event: 3, Read: 2, Unread: 1}}
	rows := maps.Clone(fresh)
	rows[uuid.New()] = snapshot.Count{ChatID: uuid.New()}
	if err := s.Update(ctx, account, nil, rows); err != nil {
		t.Fatal(err)
	}
	if _, err := s.pool.Exec(ctx, `UPDATE inbox_counts SET cached_at = now() -
		CASE WHEN membership_id=$1 THEN interval '23 hours' ELSE interval '25 hours' END`, mid); err != nil {
		t.Fatal(err)
	}
	checkCounts(t, s, account, fresh)
	prune := func(want int) {
		t.Helper()
		if err := s.Prune(ctx); err != nil {
			t.Fatal(err)
		}
		var n int
		if err := s.pool.QueryRow(ctx, "SELECT count(*) FROM inbox_counts").Scan(&n); err != nil || n != want {
			t.Fatalf("prune retained %d rows, expected %d, err=%v", n, want, err)
		}
	}
	prune(1)
	checkCounts(t, s, account, fresh)
	if _, err := s.pool.Exec(ctx, `INSERT INTO inbox_counts
		(account_id, chat_id, membership_id, last_event_seq, last_read_seq, unread_count)
		SELECT $1, gen_random_uuid(), gen_random_uuid(), 0, 0, 0 FROM generate_series(1, 100000)`, uuid.New()); err != nil {
		t.Fatal(err)
	}
	prune(100000)
	checkCounts(t, s, account, nil)
}

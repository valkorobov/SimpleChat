package core

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"slices"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/redis/go-redis/v9"
)

// The CI job supplies a dedicated Redis DB. Never flush a DB or the server's
// Lua cache. PostgreSQL writes go to a temporary table on a single connection.
func testStorage(t *testing.T, chat string) *Service {
	t.Helper()
	dsn, addr := os.Getenv("SIMPLECHAT_TEST_PRESENCE_DSN"), os.Getenv("SIMPLECHAT_TEST_REDIS_URL")
	if dsn == "" || addr == "" {
		t.Skip("requires disposable PostgreSQL and Redis")
	}
	environment(t, chat)
	s, err := configured(nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(s.Close)
	cfg, err := pgxpool.ParseConfig(dsn)
	if err != nil {
		t.Fatal("invalid test DSN")
	}
	cfg.MaxConns = 1
	cfg.AfterConnect = func(ctx context.Context, c *pgx.Conn) error {
		_, err := c.Exec(ctx, `CREATE TEMP TABLE account_presence (account_id uuid PRIMARY KEY,last_seen_at timestamptz NOT NULL)`)
		return err
	}
	s.db, err = pgxpool.NewWithConfig(t.Context(), cfg)
	if err != nil {
		t.Fatal(err)
	}
	opts, err := redis.ParseURL(addr)
	if err != nil {
		t.Fatal("invalid test Redis URL")
	}
	opts.MaxRetries = -1
	opts.ContextTimeoutEnabled = true
	s.redis = redis.NewClient(opts)
	if n, err := s.redis.Exists(t.Context(), s.prefix+"index").Result(); err != nil || n != 0 {
		t.Fatal("expected a disposable Redis database with an empty presence index")
	}
	exercise(t, s, httptest.NewRequest("GET", "/health", nil), 200)
	return s
}

func socket(t *testing.T, s *Service, account string) connection {
	t.Helper()
	c := connection{account, uuid.NewString()}
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), time.Second)
		defer cancel()
		if err := s.redis.Del(ctx, s.keys(c)[1:]...).Err(); err != nil {
			t.Error(err)
		}
		if err := s.redis.ZRem(ctx, s.prefix+"index", account).Err(); err != nil {
			t.Error(err)
		}
	})
	return c
}

func assertVisit(t *testing.T, s *Service, actor string, expected time.Time) {
	t.Helper()
	var seen time.Time
	if err := s.db.QueryRow(t.Context(), "SELECT last_seen_at FROM account_presence WHERE account_id=$1::text::uuid", actor).Scan(&seen); err != nil || !seen.Equal(expected) {
		t.Fatalf("last visit %v, want %v (err %v)", seen, expected, err)
	}
}

func TestLeaseStorage(t *testing.T) {
	actor, recipient, chatID := uuid.NewString(), uuid.NewString(), uuid.NewString()
	var changes atomic.Int32
	chat := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var input map[string]string
		if json.NewDecoder(r.Body).Decode(&input) != nil {
			t.Error("missing actor")
		}
		switch input["account_id"] {
		case actor:
			changes.Add(1)
			respond(w, 200, contacts{chatID: recipient})
		case recipient:
			respond(w, 200, contacts{chatID: actor})
		default:
			t.Error("unexpected notification")
			respond(w, 403, nil)
		}
	}))
	defer chat.Close()
	s := testStorage(t, chat.URL)
	now := time.Now().UTC().Truncate(time.Microsecond)
	s.now = func() time.Time { return now }
	ctx := t.Context()
	sub := s.redis.Subscribe(ctx, s.channel)
	defer sub.Close()
	if _, err := sub.Receive(ctx); err != nil {
		t.Fatal(err)
	}
	hint := func(count int32) {
		t.Helper()
		timeout, cancel := context.WithTimeout(ctx, 2*time.Second)
		defer cancel()
		msg, err := sub.ReceiveMessage(timeout)
		if err != nil || msg.Payload != "presence:"+recipient || changes.Load() != count {
			t.Fatalf("transition %d: unexpected hint %+v, %v", count, msg, err)
		}
	}
	check := func(online bool, expected time.Time) {
		t.Helper()
		p, err := s.visible(ctx, recipient)
		if err != nil || len(p.Items) != 1 || p.Items[0].ChatID != chatID || p.Items[0].Online != online {
			t.Fatalf("snapshot %#v err %v", p, err)
		}
		seen := p.Items[0].LastSeenAt
		if online && seen != nil || !online && (seen == nil || !seen.Equal(expected)) {
			t.Fatalf("incorrect last visit %v", seen)
		}
		assertVisit(t, s, actor, expected)
	}
	first, second, delayed := socket(t, s, actor), socket(t, s, actor), socket(t, s, actor)
	p, err := s.visible(ctx, recipient)
	if err != nil || len(p.Items) != 0 {
		t.Fatalf("unknown visit exposed: %v", err)
	}
	// Clamp a future registration inside the skew window to the server's clock.
	if ok, err := s.connect(ctx, first, now.Add(5*time.Second)); err != nil || !ok {
		t.Fatalf("first: %t %v", ok, err)
	}
	hint(1)
	check(true, now)
	if ok, err := s.connect(ctx, connection{recipient, first.id}, now); err != nil || ok {
		t.Fatalf("wrong owner: %t %v", ok, err)
	}
	if ok, err := s.connect(ctx, second, now.Add(-time.Second)); err != nil || !ok {
		t.Fatalf("second: %t %v", ok, err)
	}
	check(true, now)
	now = now.Add(10 * time.Second)
	// Force NOSCRIPT for this batch without flushing anyone else's scripts.
	original := pulseScript
	pulseScript = redis.NewScript(pulseSource + "\n-- " + uuid.NewString())
	defer func() { pulseScript = original }()
	ids := slices.Repeat([]string{first.id}, batchSize)
	ids[0], ids[1] = second.id, uuid.NewString()
	payload, _ := json.Marshal(map[string][]string{"ids": ids})
	// All leases in a batch must use the same time and expiry cutoff, even
	// when Redis has evicted the script and the pipeline has to be retried.
	clock := s.now
	reads := 0
	s.now = func() time.Time {
		reads++
		return clock()
	}
	result := exercise(t, s, privateRequest(renewPath, string(payload), heartbeatKey), 200)
	s.now = clock
	if reads != 1 {
		t.Fatalf("read the clock %d times for one renewal batch", reads)
	}
	want := []string{first.id, second.id}
	slices.Sort(want)
	var renewed []string
	if json.Unmarshal([]byte(result), &renewed) != nil || !slices.Equal(renewed, want) {
		t.Fatalf("renewed %s", result)
	}
	check(true, now)
	if ok, err := s.connect(ctx, first, now.Add(-3*time.Second)); err != nil || !ok {
		t.Fatalf("older confirm: %t %v", ok, err)
	}
	if v, err := s.redis.ZScore(ctx, s.prefix+"account:"+actor, first.id).Result(); err != nil || v != score(now) {
		t.Fatal("older connect moved a lease backwards")
	}
	check(true, now)
	owners, err := s.owners(ctx, []string{first.id})
	if err != nil || !slices.Equal(owners, []connection{first}) {
		t.Fatalf("owners %v err %v", owners, err)
	}
	now = now.Add(time.Second)
	payload, _ = json.Marshal(map[string]any{"connection_id": first.id, "lost": false})
	if body := exercise(t, s, privateRequest(disconnectPath, string(payload), heartbeatKey), 204); body != "" {
		t.Fatal("expected empty response")
	}
	if status, err := s.pulse(ctx, owners[0], "renew", now, now.Add(-lease)); err != nil || status != 0 {
		t.Fatal("renew racing disconnect reopened a closed socket")
	}
	check(true, now)
	last := now
	now = now.Add(time.Second)
	if err := s.disconnect(ctx, second.id, true); err != nil {
		t.Fatal(err)
	}
	hint(2)
	check(false, last)
	for _, c := range []connection{first, second, delayed} {
		if err := s.disconnect(ctx, c.id, false); err != nil {
			t.Fatal(err)
		}
		if ok, err := s.connect(ctx, c, now); err != nil || ok {
			t.Fatalf("reopened %t err %v", ok, err)
		}
		if ttl := s.redis.TTL(ctx, s.prefix+"closed:"+c.id).Val(); ttl < 59*time.Second || ttl > 60*time.Second {
			t.Fatalf("close ttl %v", ttl)
		}
	}
	check(false, last)
	third := socket(t, s, actor)
	payload, _ = json.Marshal(map[string]any{"account_id": actor, "connection_id": third.id, "confirmed_at": now})
	if got := exercise(t, s, privateRequest(connectPath, string(payload), heartbeatKey), 200); got != "true" {
		t.Fatal(got)
	}
	hint(3)
	last = now
	now = now.Add(lease - time.Microsecond)
	check(true, last)
	now = now.Add(time.Microsecond)
	check(false, last)
	if ids, err := s.renew(ctx, []string{third.id}); err != nil || len(ids) != 0 {
		t.Fatal("renewed expired lease")
	}
	if removed, err := s.expire(ctx); err != nil || !removed {
		t.Fatalf("expire failed %v", err)
	}
	hint(4)
	if removed, err := s.expire(ctx); err != nil || removed {
		t.Fatalf("expired twice %v", err)
	}
	check(false, last)
	if ids, err := s.renew(ctx, []string{uuid.NewString()}); err != nil || ids == nil || len(ids) != 0 {
		t.Fatal("unknown renewal should be []")
	}
}

func TestRegistrationCompletesAfterRealtimeTimeout(t *testing.T) {
	actor, recipient := uuid.NewString(), uuid.NewString()
	request, cancel := context.WithCancel(t.Context())
	defer cancel()
	chat := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// Realtime stops waiting for ready while Chat is checking visibility.
		// Redis already considers the account online, so a retry won't publish.
		cancel()
		respond(w, 200, contacts{uuid.NewString(): recipient})
	}))
	defer chat.Close()
	s := testStorage(t, chat.URL)
	c := socket(t, s, actor)
	ctx, stop := context.WithTimeout(t.Context(), 5*time.Second)
	defer stop()
	sub := s.redis.Subscribe(ctx, s.channel)
	defer sub.Close()
	if _, err := sub.Receive(ctx); err != nil {
		t.Fatal(err)
	}
	now := s.now()
	payload, _ := json.Marshal(map[string]any{"account_id": actor, "connection_id": c.id, "confirmed_at": now})
	r := privateRequest(connectPath, string(payload), heartbeatKey).WithContext(request)
	if got := exercise(t, s, r, 200); got != "true" || request.Err() == nil {
		t.Fatalf("registration returned %s, request error %v", got, request.Err())
	}
	assertVisit(t, s, actor, now)
	if msg, err := sub.ReceiveMessage(ctx); err != nil || msg.Payload != "presence:"+recipient {
		t.Fatalf("missing online notification: %v, %v", msg, err)
	}
}

func TestConcurrentTabs(t *testing.T) {
	actor := uuid.NewString()
	var changes atomic.Int32
	chat := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		changes.Add(1)
		respond(w, 200, contacts{})
	}))
	defer chat.Close()
	s := testStorage(t, chat.URL)
	var sockets []connection
	for range 24 {
		sockets = append(sockets, socket(t, s, actor))
	}
	now := s.now()
	ctx := t.Context()
	var group sync.WaitGroup
	for _, c := range sockets {
		group.Go(func() {
			if ok, err := s.connect(ctx, c, now); !ok || err != nil {
				t.Errorf("connect: %t %v", ok, err)
			}
		})
	}
	group.Wait()
	if changes.Load() != 1 {
		t.Fatal("duplicate online notifications")
	}
	accounts := make([]string, 501)
	for i := range accounts {
		accounts[i] = uuid.NewString()
	}
	accounts[500] = actor
	states, err := s.snapshot(ctx, accounts, now.Add(-lease))
	if err != nil || len(states) != 1 || !states[actor].IsZero() {
		t.Fatalf("large snapshot: %v %v", states, err)
	}
	for _, c := range sockets {
		group.Go(func() {
			if err := s.disconnect(ctx, c.id, false); err != nil {
				t.Error(err)
			}
		})
	}
	group.Wait()
	if changes.Load() != 2 {
		t.Fatal("duplicate offline notifications")
	}
}

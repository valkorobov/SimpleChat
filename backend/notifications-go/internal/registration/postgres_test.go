package registration

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"simplechat/notifications/internal/push"
)

// The opt-in database only needs TEMP privileges. Every connection builds its
// own tables, and no search path can reach the deployment's persistent data.
func postgres(t *testing.T) *fixture {
	t.Helper()
	dsn := os.Getenv("SIMPLECHAT_TEST_NOTIFICATIONS_DSN")
	if dsn == "" {
		t.Skip("set SIMPLECHAT_TEST_NOTIFICATIONS_DSN to run PostgreSQL tests")
	}
	f := setup(t)
	cfg, err := pgxpool.ParseConfig(dsn)
	if err != nil {
		t.Fatal("invalid test DSN")
	}
	migrations, err := filepath.Glob("../../../migrations/services/notifications/*.sql")
	if err != nil || len(migrations) == 0 {
		t.Fatal("missing Notifications migrations")
	}
	var sql strings.Builder
	sql.WriteString("SET search_path=pg_temp;\n")
	for _, path := range migrations {
		raw, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		sql.WriteString(strings.ReplaceAll(string(raw), "CREATE TABLE ", "CREATE TEMP TABLE "))
		sql.WriteByte('\n')
	}
	cfg.MaxConns = 1
	cfg.AfterConnect = func(ctx context.Context, conn *pgx.Conn) error {
		_, err := conn.Exec(ctx, sql.String())
		return err
	}
	f.s.DB, err = pgxpool.NewWithConfig(t.Context(), cfg)
	if err != nil {
		t.Fatal("test pool configuration failed")
	}
	if err := f.s.DB.Ping(t.Context()); err != nil {
		t.Fatal("could not initialize temporary tables")
	}
	return f
}

func (f *fixture) exec(t *testing.T, sql string, args ...any) {
	t.Helper()
	if _, err := f.s.DB.Exec(t.Context(), sql, args...); err != nil {
		t.Fatal(err)
	}
}

func (f *fixture) checkDB(t *testing.T, query string, args ...any) {
	t.Helper()
	var ok bool
	if err := f.s.DB.QueryRow(t.Context(), query, args...).Scan(&ok); err != nil {
		t.Fatal(err)
	}
	if !ok {
		t.Fatalf("invariant failed: %s", query)
	}
}

func TestPostgresWebRevisionAndJobs(t *testing.T) {
	f := postgres(t)
	now := time.Now().UTC()
	f.s.Policy = push.Policy{KeyID: "current", PublicKey: "key", EnabledSince: &now}
	sid := uuid.New()
	body := webBody(t)
	send := func(method string, id uuid.UUID, data, revision string, want int) status {
		t.Helper()
		raw := f.check(t, req(method, webPath, "web", id, data, revision), want)
		var s status
		if want == 200 && json.Unmarshal(raw, &s) != nil {
			t.Fatal("invalid web status")
		}
		return s
	}
	initial := send("GET", sid, "", "", 200)
	if !initial.SupportsEvents || initial.IncomingCallAvailable || initial.Revision != "initial" || !initial.Available || initial.Binding != nil {
		t.Fatal("wrong pre-binding state")
	}
	send("DELETE", sid, "", "initial", 204)
	send("PUT", sid, body, "initial", 409)
	revision := send("GET", sid, "", "", 200).Revision
	first := send("PUT", sid, body, revision, 200)
	if first.Binding == nil || first.Binding.Events != (events{Message: true, Membership: true, Security: true}) || first.VAPID["key_id"] != "current" {
		t.Fatal("legacy opt-in")
	}
	id := first.Binding.ID
	f.exec(t, "INSERT INTO push_jobs(device_id,event_id) VALUES ($1,1)", id)
	f.exec(t, "INSERT INTO push_jobs(device_id,message_id,membership_id) VALUES ($1,gen_random_uuid(),gen_random_uuid())", id)
	f.exec(t, "INSERT INTO push_jobs(device_id,membership_id,membership_seq) VALUES ($1,gen_random_uuid(),5)", id)
	if send("PUT", sid, body, first.Revision, 200).Revision != first.Revision {
		t.Fatal("idempotent PUT advanced revision")
	}
	send("PUT", uuid.New(), body, "initial", 409)
	send("PUT", sid, body, revision, 409)
	calls := body[:len(body)-1] + `,"events":{"message":false,"membership":false,"security":true,"incoming_call":true}}`
	send("PUT", sid, calls, first.Revision, 409)
	security := strings.Replace(calls, `"incoming_call":true`, `"incoming_call":false`, 1)
	reduced := send("PUT", sid, security, first.Revision, 200)
	if reduced.Revision == first.Revision || reduced.Binding.ID != id || reduced.Binding.Events != (events{Security: true}) {
		t.Fatal("category change failed")
	}
	f.checkDB(t, "SELECT count(*)=1 AND min(event_id)=1 FROM push_jobs")
	f.checkDB(t, `SELECT web_security_since=bound_at AND web_message_since IS NULL
        AND web_membership_since IS NULL AND web_call_since IS NULL FROM push_devices WHERE id=$1`, id)
	f.s.Policy.KeyID = "next"
	full := send("PUT", sid, strings.Replace(body, "hidden", "full", 1), reduced.Revision, 200)
	if full.Binding.Mode != "full" || full.Binding.ID != id || full.Binding.Events != reduced.Binding.Events {
		t.Fatal("rotation lost settings")
	}
	send("PUT", sid, webBody(t), full.Revision, 409)
	rebound := send("PUT", sid, strings.Replace(body, "current", "next", 1), full.Revision, 200)
	if rebound.Binding.ID == id || rebound.Binding.KeyID != "next" {
		t.Fatal("new binding inherited previous identity")
	}
	f.checkDB(t, "SELECT count(*)=0 FROM push_jobs")
	f.s.Policy = push.Policy{}
	disabled := send("GET", sid, "", "", 200)
	if disabled.Available || disabled.VAPID != nil || *disabled.Binding != *rebound.Binding {
		t.Fatal("paused pilot should retain a removable binding")
	}
	send("DELETE", sid, "", full.Revision, 409)
	send("DELETE", sid, "", rebound.Revision, 204)
	removed := send("GET", sid, "", "", 200)
	send("DELETE", sid, "", rebound.Revision, 204)
	if removed.Binding != nil || removed.Revision == rebound.Revision || send("GET", sid, "", "", 200).Revision != removed.Revision {
		t.Fatal("retried deletion advanced revision")
	}
}

func TestPostgresIOSReassignment(t *testing.T) {
	f := postgres(t)
	f.s.APNS = &push.APNS{} // registration only; no provider contact
	sid, other := uuid.New(), uuid.New()
	legacy := `{"token":"` + token + `"}`
	key := publicKey(t)
	body := legacy[:len(legacy)-1] + `,"preview":{"mode":"full","version":1,"public_key":"` + base64.StdEncoding.EncodeToString(key) + `"}}`
	f.check(t, req("PUT", devicePath, "ios", sid, legacy, ""), 204)
	var id uuid.UUID
	var bound time.Time
	var data []byte
	err := f.s.DB.QueryRow(t.Context(), `SELECT id,bound_at,ciphertext FROM push_devices WHERE session_id=$1`, sid).Scan(&id, &bound, &data)
	if err != nil {
		t.Fatal(err)
	}
	raw, err := f.s.Open(data, id[:])
	if err != nil || hex.EncodeToString(raw) != token || bytes.Contains(data, raw) {
		t.Fatal("unexpected device ciphertext")
	}
	f.exec(t, "INSERT INTO push_jobs(device_id,event_id) VALUES ($1,1)", id)
	f.check(t, req("PUT", devicePath, "ios", sid, body, ""), 204)
	f.checkDB(t, `SELECT bound_at=$2 AND preview_version=1 AND preview_public_key=$3
        AND EXISTS(SELECT 1 FROM push_jobs WHERE device_id=$1) FROM push_devices WHERE id=$1`, id, bound, key)
	f.revoked.Store(true)
	f.check(t, req("DELETE", devicePath, "ios", sid, "", ""), 401)
	f.revoked.Store(false)
	f.check(t, req("PUT", devicePath, "ios", other, legacy, ""), 204)
	f.checkDB(t, "SELECT count(*)=0 FROM push_jobs")
	f.checkDB(t, `SELECT id<>$1 AND session_id=$2 AND preview_version IS NULL AND
        preview_public_key IS NULL FROM push_devices`, id, other)
	f.check(t, req("DELETE", devicePath, "ios", other, "", ""), 204)
	f.checkDB(t, "SELECT count(*)=0 FROM push_devices")
}

type provider struct {
	received atomic.Int32
}

func (p *provider) SendVoIP(_ context.Context, _ uuid.UUID, value string, _ uuid.UUID, _ time.Time, video bool) push.Outcome {
	if value == token && video {
		p.received.Add(1)
	}
	return push.Outcome{Invalid: true, Error: "invalid"}
}

func TestPostgresVoIP(t *testing.T) {
	f := postgres(t)
	sid := uuid.New()
	verify := func(id uuid.UUID, want int) {
		t.Helper()
		r := httptest.NewRequest("POST", "/internal/voip/verify", strings.NewReader(`{"session_id":"`+id.String()+`","device_secret":"`+secret+`"}`))
		r.Header.Set("X-Internal-Token", voipKey)
		f.check(t, r, want)
	}
	pending := `{"device_secret":"` + secret + `"}`
	explicit := pending[:len(pending)-1] + `,"token":null}`
	bind := pending[:len(pending)-1] + `,"token":"` + token + `"}`
	put := func(id uuid.UUID, data string) {
		f.check(t, req("PUT", voipPath, "ios", id, data, ""), 204)
	}
	put(sid, pending)
	verify(sid, 200)
	f.s.APNS = &push.APNS{}
	put(sid, bind)
	put(sid, pending)
	f.checkDB(t, "SELECT ciphertext IS NOT NULL FROM voip_devices")
	put(sid, explicit)
	verify(sid, 200)
	f.checkDB(t, "SELECT ciphertext IS NULL FROM voip_devices")
	put(sid, bind)
	call := invitation{Account: sid, Call: uuid.New(), Expires: time.Now().Add(time.Minute), Exclude: []uuid.UUID{sid}}
	sender := new(provider)
	ring := func() {
		t.Helper()
		if err := (handler{f.s}).invite(t.Context(), call, true, sender); err != nil {
			t.Fatal(err)
		}
	}
	ring()
	if sender.received.Load() != 0 {
		t.Fatal("excluded device received a call")
	}
	call.Exclude = []uuid.UUID{}
	ring()
	verify(sid, 200)
	f.checkDB(t, "SELECT ciphertext IS NULL AND digest IS NULL FROM voip_devices")
	put(sid, bind)
	ring()
	if sender.received.Load() != 1 {
		t.Fatal("expected one ring per invitation")
	}
	f.revoked.Store(true)
	verify(sid, 403)
	f.revoked.Store(false)
	other := uuid.New()
	put(other, bind)
	verify(sid, 403)
	verify(other, 200)
	f.check(t, req("DELETE", voipPath, "ios", other, "", ""), 204)
	verify(other, 403)
}

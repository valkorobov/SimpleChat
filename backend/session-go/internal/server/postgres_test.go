package server

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
)

// Always create an empty, disposable database. Do not accept an application
// DSN even when the caller supplied one in the environment.
func postgres(t *testing.T) *pgx.Conn {
	t.Helper()
	if os.Getenv("SIMPLECHAT_TEST_SESSION_POSTGRES") != "1" {
		t.Skip("set SIMPLECHAT_TEST_SESSION_POSTGRES=1 for disposable Docker PostgreSQL tests")
	}
	password := uuid.NewString()
	t.Setenv("POSTGRES_PASSWORD", password)
	container, err := exec.Command("docker", "run", "-d", "--rm", "--tmpfs", "/var/lib/postgresql", "-e", "POSTGRES_PASSWORD", "-e", "POSTGRES_DB=identity_db", "-p", "127.0.0.1::5432", "postgres:18-alpine").Output()
	if err != nil {
		t.Fatal(err)
	}
	id := strings.TrimSpace(string(container))
	t.Cleanup(func() {
		if out, err := exec.Command("docker", "stop", "-t", "2", id).CombinedOutput(); err != nil {
			t.Errorf("stopping disposable PostgreSQL: %v %s", err, out)
		}
	})
	addr, err := exec.Command("docker", "port", id, "5432/tcp").Output()
	if err != nil {
		t.Fatal(err)
	}
	url := "@" + strings.TrimSpace(string(addr)) + "/identity_db?sslmode=disable"
	var conn *pgx.Conn
	for until := time.Now().Add(30 * time.Second); time.Now().Before(until); time.Sleep(100 * time.Millisecond) {
		conn, err = pgx.Connect(t.Context(), "postgres://postgres:"+password+url)
		if err == nil {
			break
		}
	}
	if err != nil {
		t.Fatal("failed to connect to disposable PostgreSQL")
	}
	t.Cleanup(func() { conn.Close(context.Background()) })
	scripts, err := filepath.Glob("../../../migrations/services/identity/*.sql")
	if err != nil || len(scripts) == 0 {
		t.Fatal("missing Identity migrations", err)
	}
	for _, file := range scripts {
		raw, err := os.ReadFile(file)
		if err != nil {
			t.Fatal(err)
		}
		runSQL(t, conn, string(raw))
	}
	pass := uuid.NewString()
	runSQL(t, conn, `CREATE ROLE sc_session LOGIN PASSWORD '`+pass+`';
		ALTER ROLE sc_session IN DATABASE identity_db SET simplechat.service TO 'identity';
		REVOKE ALL ON DATABASE identity_db FROM PUBLIC;
		GRANT CONNECT ON DATABASE identity_db TO sc_session;
		GRANT USAGE ON SCHEMA public TO sc_session;
		GRANT SELECT (id,account_id,client,created_at,last_user_activity_at,generation,access_hash,
		    access_expires_at,revoked_at,restricted_until),
		    UPDATE (last_user_activity_at,ip,region) ON sessions TO sc_session;
		GRANT SELECT (id,account_id,kind,created_at,count,important,superseded) ON security_events TO sc_session;
		GRANT SELECT (account_id,last_read_id) ON security_preferences TO sc_session`)
	t.Setenv("SIMPLECHAT_DATABASE_URL", "postgres://sc_session:"+pass+url)
	return conn
}

func runSQL(t *testing.T, conn *pgx.Conn, sql string, args ...any) {
	t.Helper()
	if _, err := conn.Exec(t.Context(), sql, args...); err != nil {
		t.Fatal(err)
	}
}

func TestPostgresSession(t *testing.T) {
	conn := postgres(t)
	ctx := t.Context()
	keys := configure(t)
	t.Setenv("SIMPLECHAT_INBOX_DIAGNOSTICS", "1")
	t.Setenv("SIMPLECHAT_SESSION_POOL_SIZE", "1")
	digest := sha256.Sum256([]byte(token))
	runSQL(t, conn, "INSERT INTO accounts(id,login,created_at) VALUES($1,'session_user',$2)", account, clock)
	runSQL(t, conn, `INSERT INTO sessions(id,account_id,client,created_at,last_user_activity_at,generation,
		access_hash,access_expires_at,device_name,ip,region,restricted_until)
		VALUES($1,$2,'web',$3,$3,5,$4,$5,'private name','127.0.0.1','secret',$6)`,
		sid, account, clock.Add(-time.Minute), digest[:], clock.Add(time.Minute), clock.Add(time.Hour))
	s, err := New(ctx, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(s.Close)
	now := clock
	db := database{pool: s.pool, now: func() time.Time { return now }}
	s.db = db
	h := s.Handler()
	q := request{Token: token, Client: "web"}
	actor, updated, err := db.resolve(ctx, q, timings{})
	if err != nil || updated || actor.Generation != 5 || actor.RestrictedUntil == nil || actor.Device != (device{Name: "Unknown"}) {
		t.Fatalf("passive session: %v", err)
	}
	ip := "::1"
	q.IP = &ip
	q.Activity = true
	now = clock.Add(-time.Microsecond)
	if _, changed, err := db.resolve(ctx, q, nil); err != nil || changed {
		t.Fatal("touch too early", err)
	}
	now = clock
	tm := timings{}
	actor, updated, err = db.resolve(ctx, q, tm)
	if err != nil || !updated || !actor.LastActivity.Equal(clock.Add(-time.Minute)) {
		t.Fatalf("touch should return pre-update snapshot: %v", err)
	}
	var correct bool
	if err := conn.QueryRow(ctx, `SELECT last_user_activity_at=$2 AND ip=$3 AND region IS NULL FROM sessions WHERE id=$1`, sid, clock, ip).Scan(&correct); err != nil || !correct {
		t.Fatal("incorrect committed activity", err)
	}
	if _, ok := tm["touch"]; !ok {
		t.Error("missing touch metric")
	}
	if _, changed, err := db.resolve(ctx, q, tm); err != nil || changed {
		t.Fatal("repeated touch", err)
	}
	if p, err := db.preview(ctx, account, tm); err != nil || p != nil {
		t.Fatal("empty preview", err)
	}
	runSQL(t, conn, `INSERT INTO security_events(account_id,kind,created_at,device_name,count,important,superseded) VALUES
		($1,'login',$2,'one',1,true,false),
		($1,'session_revoked',$2,'two',2,true,false),
		($1,'login',$2,'three',1,false,false),
		($1,'login',$2,'four',1,true,true),
		($1,'login',$3,'five',1,true,false)`, account, clock, clock.Add(-retention))
	runSQL(t, conn, "INSERT INTO security_preferences(account_id,last_read_id) VALUES($1,1)", account)
	w := rpc(h, "POST", "/internal/resolve-inbox", validPayload, string(keys["INBOX"]))
	var got inboxResponse
	if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &got) != nil || got.Preview == nil || got.Preview.Unread != 1 || got.Preview.ID != 2 || got.Preview.Count != 2 || got.Session.AccountID != account {
		t.Errorf("unexpected preview status %d", w.Code)
	}
	for _, path := range []string{"/internal/stats", "/internal/diagnostics", "/health"} {
		if w := rpc(h, "GET", path, ""); w.Code != 200 || strings.Contains(w.Body.String(), account) {
			t.Errorf("bad %s response", path)
		}
	}
	// A failure after the first commit must not undo the activity update.
	// Use a single live connection and revoke preview access only.
	runSQL(t, conn, "UPDATE sessions SET access_expires_at=$1", clock.Add(time.Hour))
	runSQL(t, conn, "REVOKE SELECT (kind) ON security_events FROM sc_session")
	now = clock.Add(time.Minute)
	active := strings.Replace(validPayload, "false", "true", 1)
	w = rpc(h, "POST", "/internal/resolve-inbox", active, string(keys["INBOX"]))
	if w.Code != 503 || strings.Contains(w.Body.String(), "security_events") {
		t.Fatal("expected a generic preview error", w.Code)
	}
	if err := conn.QueryRow(ctx, "SELECT last_user_activity_at=$1 AND ip IS NULL FROM sessions", now).Scan(&correct); err != nil || !correct {
		t.Fatal("preview failure rolled back the first transaction", err)
	}
	runSQL(t, conn, "GRANT SELECT (kind) ON security_events TO sc_session")
	runSQL(t, conn, "UPDATE sessions SET revoked_at=$1", now)
	if _, _, err := db.resolve(ctx, q, nil); !errors.Is(err, denied) {
		t.Fatalf("revocation not visible: %v", err)
	}
	runSQL(t, conn, "GRANT SELECT (ip) ON sessions TO sc_session")
	if err := conn.QueryRow(ctx, grantsSQL).Scan(&correct); err != nil || correct {
		t.Fatal("unexpected grants accepted", err)
	}
	if another, err := New(ctx, nil); err == nil {
		another.Close()
		t.Fatal("startup allowed excess rights")
	}
}

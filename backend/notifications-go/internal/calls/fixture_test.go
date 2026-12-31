package calls

import (
	"bytes"
	"context"
	"crypto/aes"
	"crypto/cipher"
	"encoding/json"
	"net/http"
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

	"simplechat/notifications/internal/core"
	"simplechat/notifications/internal/push"
)

const (
	identityKey = "test-identity-private-token-1234567890"
	callsKey    = "test-call-private-token-1234567890"
	origin      = "https://chat.test"
)

type admissionPush struct {
	token string
	until int64
	alert bool
}

type mockAPNS struct {
	messages []push.Payload
	token    string
	updates  []admissionPush
	result   push.Outcome
}

func (m *mockAPNS) Send(_ context.Context, _ uuid.UUID, token string, p push.Payload) push.Outcome {
	m.token = token
	m.messages = append(m.messages, p)
	return m.result
}
func (m *mockAPNS) SendAdmission(_ context.Context, _ uuid.UUID, token string, until int64, alert bool) push.Outcome {
	m.updates = append(m.updates, admissionPush{token, until, alert})
	return m.result
}

type mockWeb func(context.Context, push.Subscription, string, push.Payload, int) push.Outcome

func (m mockWeb) Send(ctx context.Context, sub push.Subscription, key string, p push.Payload, ttl int) push.Outcome {
	return m(ctx, sub, key, p, ttl)
}

type fixture struct {
	h                *server
	handler          http.Handler
	rpc              *http.ServeMux
	apns             *mockAPNS
	account, session uuid.UUID
	revoked          atomic.Bool
	checks           atomic.Int32
}

func setup(t *testing.T) *fixture {
	t.Helper()
	f := &fixture{rpc: http.NewServeMux(), apns: new(mockAPNS), account: uuid.New(), session: uuid.New()}
	f.on(t, "/internal/resolve", func(data map[string]any) any {
		now := time.Now().UTC()
		return map[string]any{
			"session_id": data["expected_id"], "account_id": f.account, "client": data["client"], "generation": 7,
			"last_user_activity_at": now, "created_at": now, "access_expires_at": now.Add(time.Hour), "revoked_at": nil,
		}
	})
	f.on(t, "/internal/push/session", func(data map[string]any) any {
		if data["account_id"] != f.account.String() || data["client"] != "web" && data["client"] != "ios" ||
			data["generation"] != nil && data["generation"] != float64(7) {
			t.Error("invalid push session check")
		}
		f.checks.Add(1)
		return !f.revoked.Load()
	})
	rpc := httptest.NewServer(f.rpc)
	t.Cleanup(rpc.Close)
	for k, v := range map[string]string{
		"WEB_ORIGIN": origin, "SESSION_OWNER": "identity", "INTERNAL_TOKEN": identityKey, "WEB_CALL_RPC_KEY": callsKey,
		"VOIP_RPC_KEY": "test-pushkit-private-token-1234567890",
		"IDENTITY_URL": rpc.URL, "CALLS_URL": rpc.URL, "CHAT_URL": rpc.URL, "SESSION_URL": rpc.URL,
	} {
		t.Setenv("SIMPLECHAT_"+k, v)
	}
	client, err := core.NewClient()
	if err != nil {
		t.Fatal(err)
	}
	block, err := aes.NewCipher(make([]byte, 32))
	if err != nil {
		t.Fatal(err)
	}
	key, err := cipher.NewGCM(block)
	if err != nil {
		t.Fatal(err)
	}
	since := time.Now().Add(-time.Hour)
	s := &core.Service{RPC: client, Key: key, Policy: push.Policy{KeyID: "current", EnabledSince: &since}}
	t.Cleanup(s.Close)
	f.h = &server{Service: s, ctx: t.Context(), apns: f.apns, enabledActivity: true, enabledWeb: true,
		slots: make(chan struct{}, 1), rings: make(chan struct{}, 1), activities: make(chan struct{}, 1),
		web: mockWeb(func(context.Context, push.Subscription, string, push.Payload, int) push.Outcome {
			t.Error("unexpected Web Push delivery")
			return push.Outcome{}
		}),
	}
	t.Cleanup(f.h.pending.Wait)
	mux := http.NewServeMux()
	f.h.routes(mux)
	f.handler = s.Handler(mux)
	return f
}

func (f *fixture) on(t *testing.T, path string, reply func(map[string]any) any) {
	t.Helper()
	f.rpc.HandleFunc("POST "+path, func(w http.ResponseWriter, r *http.Request) {
		token := identityKey
		if strings.HasPrefix(path, "/internal/calls/") {
			token = callsKey
		}
		var data map[string]any
		if r.Header.Get("X-Internal-Token") != token || json.NewDecoder(r.Body).Decode(&data) != nil {
			t.Errorf("wrong token or body on %s", path)
			w.WriteHeader(403)
			return
		}
		core.Write(w, 200, reply(data))
	})
}

// Wait for background delivery after the synchronous HTTP acknowledgement.
func (f *fixture) request(t *testing.T, method, path, client string, body any, want int) {
	t.Helper()
	raw, err := json.Marshal(body)
	if err != nil {
		t.Fatal(err)
	}
	r := httptest.NewRequest(method, path, bytes.NewReader(raw))
	r.Header.Set("Content-Type", "application/json")
	if strings.HasPrefix(path, "/internal/") {
		r.Header.Set("X-Internal-Token", client)
	} else {
		r.Header.Set("X-SimpleChat-Client", client)
		r.Header.Set("X-Session-Id", f.session.String())
		if client == "web" {
			r.Header.Set("Origin", origin)
			r.Header.Set("X-CSRF-Protection", "1")
			r.Header.Set("Cookie", "__Host-sc-access=private")
		} else {
			r.Header.Set("Authorization", "Bearer private")
		}
	}
	w := httptest.NewRecorder()
	f.handler.ServeHTTP(w, r)
	f.h.pending.Wait()
	if w.Code != want || want == 204 && w.Body.Len() != 0 {
		t.Fatalf("%s %s: got %d %s, want %d", method, path, w.Code, w.Body, want)
	}
}

// Run real migrations in one private connection. Never access permanent tables.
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
	f.h.DB, err = pgxpool.NewWithConfig(t.Context(), cfg)
	if err != nil || f.h.DB.Ping(t.Context()) != nil {
		t.Fatal("could not initialize temporary tables")
	}
	return f
}

func (f *fixture) exec(t *testing.T, sql string, args ...any) {
	t.Helper()
	if _, err := f.h.DB.Exec(t.Context(), sql, args...); err != nil {
		t.Error(err)
	}
}

func (f *fixture) checkDB(t *testing.T, query string, args ...any) {
	t.Helper()
	var ok bool
	if err := f.h.DB.QueryRow(t.Context(), query, args...).Scan(&ok); err != nil {
		t.Fatal(err)
	}
	if !ok {
		t.Fatalf("invariant failed: %s", query)
	}
}

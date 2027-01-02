package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"

	"simplechat/chat-read/probe"
)

const (
	sid          = "23eed645-e230-4ea9-837d-5212a317dd1d"
	account      = "a61db2fb-68dd-444f-afbd-1e4fd11381fa"
	token        = "opaque-access-token"
	validPayload = `{"access_token":"` + token + `","client":"web","expected_id":"` + sid + `","activity":false,"ip":null}`
	traceID      = "00000000000000000000000000000001"
)

var clock = time.Date(2026, 1, 1, 12, 30, 0, 0, time.UTC)

func configure(t *testing.T) credentials {
	t.Helper()
	t.Setenv("SIMPLECHAT_SERVICE", "session")
	t.Setenv(activeEnv, activeKey)
	for _, name := range []string{"CHAT", "CHAT_READ", "CHAT_WRITE", "PROFILE", "PRESENCE", "NOTIFICATIONS", "CALLS", "FILE_DELIVERY", "INBOX"} {
		t.Setenv("SIMPLECHAT_SESSION_"+name+"_RPC_KEY", name+strings.Repeat("x", 32))
	}
	keys, err := loadKeys()
	if err != nil {
		t.Fatal(err)
	}
	return keys
}

func TestConfiguration(t *testing.T) {
	keys := configure(t)
	t.Setenv("SIMPLECHAT_DATABASE_URL", "postgres://sc_session@localhost/identity_db")
	t.Setenv("SIMPLECHAT_SESSION_POOL_SIZE", "")
	cfg, err := poolConfig(true)
	if err != nil || cfg.MaxConns != 8 || cfg.ConnConfig.RuntimeParams["application_name"] != "session" {
		t.Fatalf("default configuration: %v", err)
	}
	for name, invalid := range map[string]string{
		"SIMPLECHAT_SERVICE":                       "identity",
		"SIMPLECHAT_SESSION_CHAT_RPC_KEY":          "",
		"SIMPLECHAT_SESSION_FILE_DELIVERY_RPC_KEY": string(keys["INBOX"]),
		"SIMPLECHAT_INTERNAL_TOKEN":                string(keys["CHAT"]),
		"SIMPLECHAT_SESSION_CALLS_RPC_KEY":         strings.Repeat("a", 31),
	} {
		t.Run(name, func(t *testing.T) {
			t.Setenv(name, invalid)
			if _, err := loadKeys(); err == nil {
				t.Error("allowed invalid credentials")
			}
		})
	}
	for i, invalid := range []string{"", "postgres://sc_identity@localhost/identity_db", "postgres://sc_session@localhost/chat_db"} {
		t.Run(fmt.Sprint("dsn", i), func(t *testing.T) {
			t.Setenv("SIMPLECHAT_DATABASE_URL", invalid)
			if _, err := poolConfig(false); err == nil {
				t.Error("allowed wrong database")
			}
		})
	}
	for _, bad := range []string{"-1", "0", "foo", "16"} {
		t.Setenv("SIMPLECHAT_SESSION_POOL_SIZE", bad)
		if _, err := poolConfig(false); err == nil {
			t.Error("allowed bad pool size", bad)
		}
	}
}

func TestSessionValidity(t *testing.T) {
	id := sid
	q := request{Client: "web", ExpectedID: &id}
	s := session{Client: "web", ID: id, Expires: clock.Add(time.Minute), LastActivity: clock.Add(-time.Hour), RestrictedUntil: &clock}
	if !s.active(q, clock) {
		t.Fatal("valid session denied")
	}
	other := account
	if s.active(request{Client: "ios"}, clock) || s.active(request{Client: "web", ExpectedID: &other}, clock) {
		t.Error("other identity accepted")
	}
	q.ExpectedID = nil
	if !s.active(q, clock) || s.active(q, s.Expires) {
		t.Error("optional id or expiry boundary")
	}
	s.LastActivity = clock.Add(-inactivity)
	if s.active(q, clock) || !s.active(q, clock.Add(-time.Microsecond)) {
		t.Error("inactivity boundary")
	}
	s.Revoked = &clock
	if s.active(q, clock.Add(-time.Hour)) {
		t.Error("revoked session accepted")
	}
}

type stub struct {
	got                           []request
	previewFor                    []string
	resolutionError, previewError error
	event                         *preview
}

func (s *stub) resolve(_ context.Context, q request, _ timings) (session, bool, error) {
	s.got = append(s.got, q)
	return session{ID: sid, AccountID: account, Client: "web", Device: device{Name: "Unknown"}}, q.Activity, s.resolutionError
}

func (s *stub) preview(_ context.Context, actor string, _ timings) (*preview, error) {
	s.previewFor = append(s.previewFor, actor)
	return s.event, s.previewError
}

func rpc(handler http.Handler, method, path, body string, keys ...string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(method, path, strings.NewReader(body))
	for _, key := range keys {
		req.Header.Add("X-Internal-Token", key)
	}
	req.Header.Set("X-Load-Trace", traceID)
	w := httptest.NewRecorder()
	handler.ServeHTTP(w, req)
	return w
}

func TestKeyScopeAndInvalidBodies(t *testing.T) {
	db := &stub{}
	keys := configure(t)
	h := (&Server{db: db, keys: keys}).Handler()
	inbox := string(keys["INBOX"])
	for _, values := range [][]string{nil, {""}, {"not-a-key"}, {string(keys["CHAT"])}, {inbox, inbox}} {
		w := rpc(h, "POST", "/internal/resolve-inbox", validPayload, values...)
		if w.Code != 403 {
			t.Errorf("want forbidden, got %d", w.Code)
		}
	}
	for _, value := range []string{"{}", validPayload + "null", strings.Repeat(" ", 1<<17) + validPayload,
		strings.Replace(validPayload, `"ip":null`, `"ip":null,"account_id":"`+account+`"`, 1),
		strings.Replace(validPayload, "web", "android", 1),
		strings.Replace(validPayload, sid, "not-a-uuid", 1),
		strings.Replace(validPayload, "false", "null", 1),
		strings.Replace(validPayload, `,"ip":null`, "", 1)} {
		w := rpc(h, "POST", "/internal/resolve-inbox", value, inbox)
		if w.Code != 422 || strings.Contains(w.Body.String(), token) {
			t.Errorf("unexpected invalid request response %d", w.Code)
		}
	}
	if len(db.got) != 0 || len(db.previewFor) != 0 {
		t.Fatal("database reached for forbidden request")
	}
	for owner, key := range keys {
		if owner == "REALTIME" {
			continue
		}
		w := rpc(h, "POST", "/internal/resolve", validPayload, string(key))
		if w.Code != 200 || strings.Contains(w.Body.String(), "preview") || len(db.previewFor) != 0 {
			t.Error("invalid non-Inbox response", w.Code)
		}
	}
	for _, url := range []string{"/v1/sessions", "/internal/security-preview", "/internal/diagnostics"} {
		if w := rpc(h, "GET", url, "", inbox); w.Code != 404 {
			t.Errorf("%s unexpectedly exposed", url)
		}
	}
}

func TestCombinedResponseAndFailureSemantics(t *testing.T) {
	keys := configure(t)
	db := &stub{}
	s := &Server{db: db, keys: keys}
	h := s.Handler()
	body := strings.Replace(strings.Replace(validPayload, `"`+sid+`"`, "null", 1), "false", "true", 1)
	call := func(status int) string {
		t.Helper()
		w := rpc(h, "POST", "/internal/resolve-inbox", body, string(keys["INBOX"]))
		if w.Code != status || w.Header().Get("Cache-Control") != "no-store" || strings.Contains(w.Body.String(), token) || strings.Contains(w.Body.String(), "internal detail") {
			t.Fatalf("unexpected status or response data: %d", w.Code)
		}
		return w.Body.String()
	}
	db.resolutionError = denied
	if !strings.Contains(call(401), "invalid_session") {
		t.Error("invalid session code")
	}
	db.resolutionError = errors.New("internal detail")
	call(503)
	if len(db.previewFor) != 0 || s.updated.Load() != 0 {
		t.Fatal("failed resolve reached preview or recorded activity")
	}
	db.resolutionError = nil
	db.previewError = errors.New("internal detail")
	call(503)
	if s.updated.Load() != 1 || len(db.got) != 3 || len(db.previewFor) != 1 {
		t.Error("preview failure must preserve committed touch with no retry")
	}
	db.previewError = nil
	if !strings.Contains(call(200), `"preview":null`) {
		t.Error("missing explicit null")
	}
	db.event = &preview{ID: 33, Kind: "login", Count: 1, Unread: 1}
	var response inboxResponse
	if err := json.Unmarshal([]byte(call(200)), &response); err != nil || response.Preview == nil || response.Preview.Unread != 1 || response.Session.ID != sid {
		t.Error("bad combined result", err)
	}
	for _, id := range db.previewFor {
		if id != account {
			t.Error("caller controls account id")
		}
	}
	for _, q := range db.got {
		if q.IP != nil || q.ExpectedID != nil || !q.Activity {
			t.Error("bad wire decoding")
		}
	}
}

func TestDiagnosticPrivacy(t *testing.T) {
	t.Setenv("SIMPLECHAT_INBOX_DIAGNOSTICS", "1")
	keys := configure(t)
	h := (&Server{db: &stub{}, keys: keys, diagnostics: probe.New()}).Handler()
	rpc(h, "POST", "/internal/resolve-inbox", validPayload, string(keys["INBOX"]))
	rpc(h, "POST", "/internal/resolve-inbox", validPayload, string(keys["INBOX"]))
	w := rpc(h, "GET", "/internal/diagnostics", "")
	var snapshot map[string]timings
	if err := json.Unmarshal(w.Body.Bytes(), &snapshot); err != nil || snapshot[traceID]["resolve_inbox"] != 2 || snapshot[traceID]["attempts"] != 2 {
		t.Error("missing diagnostic", err)
	}
	for _, value := range []string{token, account, sid, string(keys["INBOX"])} {
		if strings.Contains(w.Body.String(), value) {
			t.Error("sensitive diagnostic")
		}
	}
}

func (s *stub) active(_ context.Context, ids []uuid.UUID, _ timings) ([]activeGrant, error) {
	if s.resolutionError != nil {
		return nil, s.resolutionError
	}
	out := []activeGrant{}
	for _, id := range ids {
		if id.String() == sid {
			out = append(out, activeGrant{account, sid, 5})
		}
	}
	return out, nil
}

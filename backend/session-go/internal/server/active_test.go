package server

import (
	"encoding/json"
	"errors"
	"strings"
	"testing"
)

const (
	activePath = "/internal/realtime/active"
	activeKey  = "realtime-credentials-for-internal-test"
	activeEnv  = "SIMPLECHAT_SESSION_REALTIME_RPC_KEY"
)

func TestRealtimeCredentials(t *testing.T) {
	keys := configure(t)
	common := strings.Repeat("x", 64)
	t.Setenv("SIMPLECHAT_INTERNAL_TOKEN", common)
	for _, bad := range []string{"", strings.Repeat("a", 31), strings.Repeat("a", 33) + " ", common, string(keys["INBOX"]), string(keys["CHAT_READ"])} {
		t.Setenv(activeEnv, bad)
		if _, err := loadKeys(); err == nil {
			t.Fatal("invalid or reused active credential accepted")
		}
	}
	keys = configure(t)
	db := &stub{}
	s := &Server{db: db, keys: keys}
	h := s.Handler()
	for _, values := range [][]string{nil, {""}, {common}, {activeKey, activeKey}, {activeKey, string(keys["INBOX"])}} {
		if w := rpc(h, "POST", activePath, `{"ids":[]}`, values...); w.Code != 403 {
			t.Fatal("missing or duplicate credential accepted")
		}
	}
	for name, key := range keys {
		if name != "REALTIME" && rpc(h, "POST", activePath, `{"ids":[]}`, string(key)).Code != 403 {
			t.Errorf("%s unexpectedly allowed to call active", name)
		}
	}
	for _, path := range []string{"/internal/resolve", "/internal/resolve-inbox"} {
		if w := rpc(h, "POST", path, validPayload, activeKey); w.Code != 403 {
			t.Errorf("Realtime unexpectedly allowed to call %s", path)
		}
	}
	if len(db.got) != 0 || s.active.requests.Load() != 0 {
		t.Fatal("unauthorized request reached database")
	}
}

func TestActiveWireFormat(t *testing.T) {
	db := &stub{}
	s := &Server{db: db, keys: configure(t)}
	h := s.Handler()
	call := func(body string, status int) string {
		t.Helper()
		w := rpc(h, "POST", activePath, body, activeKey)
		if w.Code != status || w.Header().Get("Cache-Control") != "no-store" {
			t.Fatalf("unexpected status or cache policy %d", w.Code)
		}
		return strings.TrimSpace(w.Body.String())
	}
	for _, body := range []string{"", "{}", "[]", "null", `{"ids":null}`, `{"ids":""}`, `{"IDS":[]}`, `{"ids":[null]}`, `{"ids":[4]}`,
		`{"ids":["` + sid + `","nope"]}`, `{"ids":["x` + sid + `x"]}`, `{"ids":[]}{}`, strings.Repeat(" ", 4<<20) + `{"ids":[]}`} {
		if call(body, 422) != `{"code":"invalid_request"}` {
			t.Error("malformed active request leaked input")
		}
	}
	for _, body := range []string{`{"ids":[]}`, `{"ids":["` + account + `"]}`} {
		if got := call(body, 200); got != "[]" {
			t.Fatalf("empty response: %q", got)
		}
	}
	body := `{"ids":["` + sid + `","` + strings.ToUpper(sid) + `","` + account + `"]}`
	raw := call(body, 200)
	var rows [][]any
	if json.Unmarshal([]byte(raw), &rows) != nil || len(rows) != 1 || len(rows[0]) != 3 ||
		rows[0][0] != account || rows[0][1] != sid || rows[0][2] != float64(5) {
		t.Fatal("incorrect active triples")
	}
	db.resolutionError = errors.New("private column")
	if call(body, 503) != `{"code":"service_unavailable"}` {
		t.Fatal("failed query leaked internal details")
	}
	if s.active.requests.Load() != 4 || s.active.ids.Load() != 5 || s.active.results.Load() != 1 || s.active.failures.Load() != 1 {
		t.Fatal("incorrect batch counters")
	}
}

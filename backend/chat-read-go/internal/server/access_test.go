package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func accessEnv(t *testing.T, owner string) {
	t.Helper()
	t.Setenv("SIMPLECHAT_CHAT_ACCESS_OWNER", owner)
	t.Setenv("SIMPLECHAT_CHAT_READ_READERS_RPC_KEY", strings.Repeat("r", 32))
	t.Setenv("SIMPLECHAT_CHAT_READ_PRESENCE_RPC_KEY", strings.Repeat("p", 32))
	t.Setenv("SIMPLECHAT_CHAT_READ_TYPING_RPC_KEY", strings.Repeat("t", 32))
	t.Setenv("SIMPLECHAT_INBOX_RPC_KEY", key)
	t.Setenv("SIMPLECHAT_CHAT_ACCESS_STATS", "0")
}

func TestAccessConfig(t *testing.T) {
	accessEnv(t, "chat-read")
	for _, owner := range []string{"chat", "chat-read"} {
		t.Setenv("SIMPLECHAT_CHAT_ACCESS_OWNER", owner)
		a, err := loadAccess()
		if err != nil || len(a.keys) != 3 || a.stats != nil {
			t.Fatalf("full key set rejected for %s", owner)
		}
	}
	for _, test := range []struct{ name, value string }{
		{"CHAT_ACCESS_OWNER", "unknown"},
		{"CHAT_ACCESS_OWNER", ""},
		{"CHAT_READ_READERS_RPC_KEY", ""},
		{"CHAT_READ_TYPING_RPC_KEY", "short"},
		{"CHAT_READ_TYPING_RPC_KEY", strings.Repeat("p", 32)},
		{"CHAT_READ_PRESENCE_RPC_KEY", key},
		{"CHAT_READ_PRESENCE_RPC_KEY", strings.Repeat(" ", 32)},
		{"INTERNAL_TOKEN", strings.Repeat("r", 32)},
		{"CHAT_READ_IDENTITY_RPC_KEY", strings.Repeat("p", 32)},
		{"SESSION_RPC_KEY", strings.Repeat("t", 32)},
	} {
		t.Run(test.name, func(t *testing.T) {
			t.Setenv("SIMPLECHAT_"+test.name, test.value)
			if _, err := loadAccess(); err == nil {
				t.Fatal("invalid configuration accepted")
			}
		})
	}
	for _, suffix := range []string{"READERS", "TYPING", "PRESENCE"} {
		t.Setenv("SIMPLECHAT_CHAT_READ_"+suffix+"_RPC_KEY", "")
	}
	if _, err := loadAccess(); err == nil {
		t.Fatal("chat-read requires credentials")
	}
	t.Setenv("SIMPLECHAT_CHAT_ACCESS_OWNER", "chat")
	a, err := loadAccess()
	if err != nil || len(a.keys) != 0 {
		t.Fatal("existing deployment without credentials must still start")
	}
	h := (&Server{inboxKey: key, access: a}).Handler()
	for _, route := range []string{"readers", "peers", "typing-peer"} {
		requestAccess(t, h, "POST", "/internal/realtime/"+route, "{}", 404, key)
	}
}

func requestAccess(t *testing.T, h http.Handler, method, path, body string, status int, tokens ...string) string {
	t.Helper()
	r := httptest.NewRequest(method, path, strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json")
	for _, token := range tokens {
		r.Header.Add("X-Internal-Token", token)
	}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != status || w.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("%s %s: got %d, want %d", method, path, w.Code, status)
	}
	return w.Body.String()
}

func TestAccessCredentialsAndBodies(t *testing.T) {
	accessEnv(t, "chat-read")
	a, err := loadAccess()
	if err != nil {
		t.Fatal(err)
	}
	h := (&Server{inboxKey: key, access: a}).Handler()
	requestAccess(t, h, "GET", "/internal/access-stats", "", 404, key)
	for method, token := range a.keys {
		path := "/internal/realtime/" + method
		for _, invalid := range [][]string{nil, {""}, {key}, {token, token}, {token, key}} {
			requestAccess(t, h, "POST", path, "{}", 403, invalid...)
		}
		for name, other := range a.keys {
			if name != method {
				requestAccess(t, h, "POST", path, "{}", 403, other)
			}
		}
		requestAccess(t, h, "POST", "/internal/inbox/snapshot", "{}", 403, token)
		for _, body := range []string{
			"", "[]", "null", "{} {}", strings.Repeat(" ", 4096) + "{}",
			`{"chat_id":null,"account_id":1}`, `{"chat_id":"bad","account_id":"bad"}`,
			`{"CHAT_ID":"` + id + `","ACCOUNT_ID":"` + id + `","MEMBERSHIP_ID":"` + id + `"}`,
		} {
			requestAccess(t, h, "POST", path, body, 422, token)
		}
	}
	fields := map[string]string{"chat_id": id, "account_id": id, "membership_id": id}
	for _, test := range []struct {
		method string
		fields []string
	}{
		{"readers", []string{"chat_id"}},
		{"peers", []string{"account_id"}},
		{"typing-peer", []string{"chat_id", "account_id", "membership_id"}},
	} {
		valid := map[string]string{"ignored": "extra"}
		for _, name := range test.fields {
			valid[name] = fields[name]
		}
		body, _ := json.Marshal(valid)
		req := httptest.NewRequest("POST", "/", strings.NewReader(string(body)))
		if op, err := accessRequest(req, test.method); err != nil || op == nil {
			t.Errorf("%s rejected valid request", test.method)
		}
		for _, name := range test.fields {
			delete(valid, name)
			body, _ := json.Marshal(valid)
			requestAccess(t, h, "POST", "/internal/realtime/"+test.method, string(body), 422, a.keys[test.method])
			valid[name] = id
		}
	}
}

func TestAccessStats(t *testing.T) {
	accessEnv(t, "chat")
	t.Setenv("SIMPLECHAT_CHAT_ACCESS_STATS", "1")
	a, err := loadAccess()
	if err != nil {
		t.Fatal(err)
	}
	h := (&Server{inboxKey: key, access: a}).Handler()
	for _, tokens := range [][]string{nil, {key, key}, {a.keys["peers"]}} {
		requestAccess(t, h, "GET", "/internal/access-stats", "", 403, tokens...)
	}
	a.stats["readers"].record(time.Now(), map[string]int64{"status": 200, "rows": 2, "sql": 10, "pool_acquire": 5})
	a.stats["readers"].record(time.Now(), map[string]int64{"status": 503, "rows": 9, "pool_acquire": 100})
	body := requestAccess(t, h, "GET", "/internal/access-stats", "", 200, key)
	var got map[string]int64
	if json.Unmarshal([]byte(body), &got) != nil || len(got) != 18 {
		t.Fatalf("unexpected metrics: %s", body)
	}
	for name, want := range map[string]int64{"readers": 2, "readers_failures": 1, "readers_results": 2, "readers_sql_us": 10, "readers_pool_us": 105, "typing_peer": 0, "peers": 0} {
		if v, ok := got[name]; !ok || v != want {
			t.Errorf("%s: got %d, want %d", name, v, want)
		}
	}
}

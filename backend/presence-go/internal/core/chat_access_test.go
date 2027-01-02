package core

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/google/uuid"
)

func TestChatAccessOwner(t *testing.T) {
	for _, owner := range []string{"chat", "chat-read"} {
		t.Run(owner, func(t *testing.T) {
			key, statsKey := peersKey, strings.Repeat("h", 32)
			if owner == "chat-read" {
				key = strings.Repeat("f", 32)
				t.Setenv("SIMPLECHAT_CHAT_READ_PRESENCE_RPC_KEY", key)
			}
			t.Setenv("SIMPLECHAT_CHAT_ACCESS_OWNER", owner)
			t.Setenv("SIMPLECHAT_CHAT_ACCESS_STATS", "1")
			t.Setenv("SIMPLECHAT_CHAT_ACCESS_STATS_KEY", statsKey)
			var calls atomic.Int32
			selected := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var body map[string]uuid.UUID
				if r.Method != "POST" || r.URL.Path != "/internal/realtime/peers" || r.Header.Get("X-Internal-Token") != key ||
					json.NewDecoder(r.Body).Decode(&body) != nil || len(body) != 1 || body["account_id"] == uuid.Nil {
					t.Error("invalid peers request")
				}
				switch calls.Add(1) {
				case 1:
					respond(w, 200, contacts{})
				case 2:
					respond(w, 200, contacts{uuid.NewString(): "invalid"})
				default:
					w.WriteHeader(503)
				}
			}))
			defer selected.Close()
			other := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
				t.Error("contacted unselected owner")
			}))
			defer other.Close()
			chat, read := selected.URL, other.URL
			if owner == "chat-read" {
				chat, read = read, chat
			}
			environment(t, chat)
			t.Setenv("SIMPLECHAT_CHAT_READ_URL", read)
			if err := CheckAccess(t.Context()); err != nil || calls.Load() != 1 {
				t.Fatal("invalid preflight", err)
			}
			s, err := configured(nil)
			if err != nil {
				t.Fatal(err)
			}
			defer s.Close()
			if _, err := s.visible(t.Context(), uuid.NewString()); err == nil {
				t.Fatal("accepted malformed peers")
			}
			if err := s.notify(t.Context(), uuid.NewString()); err == nil {
				t.Fatal("accepted peers outage")
			}
			get := func(status int, keys ...string) string {
				req := httptest.NewRequest("GET", "/internal/access-stats", nil)
				req.Header["X-Internal-Token"] = keys
				return exercise(t, s, req, status)
			}
			get(403, key)
			get(403, statsKey, statsKey)
			var totals map[string]int64
			if json.Unmarshal([]byte(get(200, statsKey)), &totals) != nil || len(totals) != 6 || calls.Load() != 4 ||
				totals["peers"] != 3 || totals["peers_checks"] != 2 || totals["peers_retries"] != 1 || totals["peers_failures"] != 2 ||
				totals["peers_rpc_us"] <= 0 || totals["peers_pool_us"] <= 0 {
				t.Fatal(totals)
			}
		})
	}
}

func TestChatAccessConfig(t *testing.T) {
	environment(t, "http://chat:8000")
	t.Setenv("SIMPLECHAT_CHAT_ACCESS_STATS", "0")
	s, err := configured(nil)
	if err != nil || s.chatOwner != "chat" || s.chatKey != peersKey {
		t.Fatal("invalid default route", err)
	}
	defer s.Close()
	exercise(t, s, httptest.NewRequest("GET", "/internal/access-stats", nil), 404)
	t.Setenv("SIMPLECHAT_CHAT_ACCESS_OWNER", "chat-read")
	t.Setenv("SIMPLECHAT_CHAT_READ_PRESENCE_RPC_KEY", strings.Repeat("f", 32))
	s, err = configured(nil)
	if err != nil || s.chatURL != "http://chat-read:8000" || s.heartbeatKey != heartbeatKey {
		t.Fatal("invalid reader route", err)
	}
	defer s.Close()
	for _, tc := range [][2]string{
		{"CHAT_ACCESS_OWNER", "auto"}, {"CHAT_READ_URL", "http://chat-read:8000/path"},
		{"CHAT_READ_PRESENCE_RPC_KEY", ""}, {"CHAT_READ_PRESENCE_RPC_KEY", "short"},
		{"CHAT_READ_PRESENCE_RPC_KEY", peersKey}, {"CHAT_READ_PRESENCE_RPC_KEY", identityKey},
		{"INBOX_RPC_KEY", strings.Repeat("f", 32)}, {"CHAT_ACCESS_STATS", "1"},
	} {
		t.Run(tc[0], func(t *testing.T) {
			t.Setenv("SIMPLECHAT_"+tc[0], tc[1])
			if _, err := configured(nil); err == nil {
				t.Fatal("accepted invalid configuration")
			}
		})
	}
}

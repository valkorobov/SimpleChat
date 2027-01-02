package server

import (
	"encoding/json"
	"errors"
	"fmt"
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
			setConfigEnv(t)
			t.Setenv("SIMPLECHAT_CHAT_ACCESS_OWNER", owner)
			t.Setenv("SIMPLECHAT_CHAT_ACCESS_STATS", "1")
			t.Setenv("SIMPLECHAT_REALTIME_STATS", "0")
			statsKey := strings.Repeat("h", 32)
			t.Setenv("SIMPLECHAT_CHAT_ACCESS_STATS_KEY", statsKey)
			readerKey, typingKey := env("INTERNAL_TOKEN", ""), env("TYPING_RPC_KEY", "")
			if owner == "chat-read" {
				readerKey, typingKey = strings.Repeat("f", 32), strings.Repeat("g", 32)
				t.Setenv("SIMPLECHAT_CHAT_READ_READERS_RPC_KEY", readerKey)
				t.Setenv("SIMPLECHAT_CHAT_READ_TYPING_RPC_KEY", typingKey)
			}
			var down atomic.Bool
			var readers, typing atomic.Int32
			selected := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var ids map[string]uuid.UUID
				if r.Method != "POST" || json.NewDecoder(r.Body).Decode(&ids) != nil || ids["chat_id"] == uuid.Nil {
					t.Error("invalid access probe")
				}
				key := r.Header.Get("X-Internal-Token")
				var result string
				switch r.URL.Path {
				case "/internal/realtime/readers":
					if key != readerKey || len(ids) != 1 {
						t.Error("invalid readers credentials or body")
					}
					readers.Add(1)
					result = "[]"
				case "/internal/realtime/typing-peer":
					if key != typingKey || len(ids) != 3 || ids["account_id"] == uuid.Nil || ids["membership_id"] == uuid.Nil {
						t.Error("invalid typing credentials or body")
					}
					typing.Add(1)
					result = "null"
				default:
					t.Error("unexpected route", r.URL.Path)
				}
				if down.Load() {
					w.WriteHeader(503)
					return
				}
				fmt.Fprint(w, result)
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
			t.Setenv("SIMPLECHAT_CHAT_URL", chat)
			t.Setenv("SIMPLECHAT_CHAT_READ_URL", read)
			cfg, err := ConfigFromEnv()
			if err != nil || cfg.chat.name != owner || cfg.typing.name != owner || cfg.session.name != "session" || cfg.identity.name != "identity" {
				t.Fatalf("invalid access configuration: %v", err)
			}
			if err := CheckAccess(t.Context(), cfg); err != nil || readers.Load() != 1 || typing.Load() != 1 {
				t.Fatalf("invalid preflight: %v", err)
			}
			// The CLI runs separately and its probes are not live traffic.
			cfg, err = ConfigFromEnv()
			if err != nil {
				t.Fatal(err)
			}
			down.Store(true)
			r := newRPC(cfg, nil, instruments())
			defer r.close()
			if ok, err := r.readers.check(t.Context(), uuid.New(), uuid.New()); ok || !errors.Is(err, resync) {
				t.Fatal("reader failed open")
			}
			if _, err := r.peer(t.Context(), uuid.New(), uuid.New(), uuid.New()); !errors.Is(err, resync) {
				t.Fatal("typing failed open")
			}
			h := (&Server{cfg: cfg}).Handler()
			get := func(path string, status int, keys ...string) *httptest.ResponseRecorder {
				req := httptest.NewRequest("GET", path, nil)
				req.Header["X-Internal-Token"] = keys
				w := httptest.NewRecorder()
				h.ServeHTTP(w, req)
				if w.Code != status {
					t.Fatalf("%s got %d, want %d", path, w.Code, status)
				}
				return w
			}
			const path = "/internal/access-stats"
			get("/internal/stats", 404, cfg.identity.key)
			get(path, 403, readerKey)
			get(path, 403, statsKey, statsKey)
			w := get(path, 200, statsKey)
			var totals map[string]int64
			if json.Unmarshal(w.Body.Bytes(), &totals) != nil || len(totals) != 12 || readers.Load() != 3 || typing.Load() != 2 ||
				totals["readers"] != 2 || totals["readers_retries"] != 1 || totals["readers_checks"] != 1 || totals["readers_failures"] != 1 ||
				totals["typing_peer"] != 1 || totals["typing_peer_retries"] != 0 || totals["typing_peer_checks"] != 1 || totals["typing_peer_failures"] != 1 {
				t.Fatal(totals)
			}
		})
	}
}

func TestChatAccessConfig(t *testing.T) {
	setConfigEnv(t)
	t.Setenv("SIMPLECHAT_CHAT_ACCESS_STATS", "0")
	cfg, err := ConfigFromEnv()
	if err != nil || cfg.access != nil || cfg.chat.name != "chat" {
		t.Fatal("invalid default route", err)
	}
	t.Setenv("SIMPLECHAT_CHAT_ACCESS_OWNER", "chat-read")
	t.Setenv("SIMPLECHAT_TYPING", "0")
	t.Setenv("SIMPLECHAT_CHAT_READ_READERS_RPC_KEY", strings.Repeat("f", 32))
	t.Setenv("SIMPLECHAT_CHAT_READ_TYPING_RPC_KEY", strings.Repeat("g", 32))
	cfg, err = ConfigFromEnv()
	if err != nil || !cfg.typingDisabled || cfg.chat.url != "http://chat-read:8000" || cfg.typing.url != cfg.chat.url {
		t.Fatal("missing preflight route or typing unexpectedly enabled", err)
	}
	for _, tc := range [][2]string{
		{"CHAT_ACCESS_OWNER", ""}, {"CHAT_ACCESS_OWNER", "auto"}, {"CHAT_READ_URL", "http://chat-read:8000/path"},
		{"CHAT_READ_TYPING_RPC_KEY", ""}, {"CHAT_READ_READERS_RPC_KEY", "short"},
		{"CHAT_READ_READERS_RPC_KEY", env("INTERNAL_TOKEN", "")}, {"CHAT_READ_TYPING_RPC_KEY", env("TYPING_RPC_KEY", "")},
		{"CHAT_READ_TYPING_RPC_KEY", env("CHAT_READ_READERS_RPC_KEY", "")}, {"INBOX_RPC_KEY", env("CHAT_READ_TYPING_RPC_KEY", "")},
		{"CHAT_ACCESS_STATS", "1"},
	} {
		t.Run(tc[0], func(t *testing.T) {
			t.Setenv("SIMPLECHAT_"+tc[0], tc[1])
			if _, err := ConfigFromEnv(); err == nil {
				t.Fatal("accepted invalid configuration")
			}
		})
	}
}

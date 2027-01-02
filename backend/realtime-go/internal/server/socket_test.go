package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/gorilla/websocket"
	"go.opentelemetry.io/otel/trace"
)

// Exercise the actual upgrade and both halves of a connection. Change access
// between notifications without depending on Kafka, Redis or the wall clock.
type endpoint struct {
	*Server
	origin, ws   string
	identity     grant
	generation   atomic.Int64
	allowed      atomic.Bool
	activeStatus atomic.Int32
	client       atomic.Value
}

func newTestServer(t *testing.T) *endpoint {
	t.Helper()
	e := &endpoint{origin: "https://chat.test", identity: grant{uuid.New(), uuid.New(), 1}}
	e.generation.Store(1)
	owners := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		enc := json.NewEncoder(w)
		switch r.URL.Path {
		case "/internal/realtime/consume":
			var in map[string]string
			if json.NewDecoder(r.Body).Decode(&in) != nil || in["ticket"] != "valid" {
				w.WriteHeader(401)
				return
			}
			e.client.Store(in["client"])
			enc.Encode(e.identity)
		case "/internal/realtime/active":
			if r.Header.Get("X-Internal-Token") != "session-token" {
				t.Error("active must use the dedicated Session key")
			}
			if status := e.activeStatus.Load(); status != 0 {
				w.WriteHeader(int(status))
				return
			}
			enc.Encode([][]any{{e.identity.Account, e.identity.Session, e.generation.Load()}})
		case "/internal/realtime/readers":
			if !e.allowed.Load() {
				io.WriteString(w, "[]")
				return
			}
			enc.Encode([]uuid.UUID{e.identity.Account})
		case "/internal/presence/connect":
			io.WriteString(w, "false")
		case "/internal/presence/disconnect":
			w.WriteHeader(204)
		default:
			t.Errorf("unexpected RPC path %q", r.URL.Path)
		}
	}))
	t.Cleanup(owners.Close)
	cfg := Config{WebOrigin: e.origin, groups: true, stats: counters(),
		identity: target{"identity", owners.URL, "token"}, chat: target{"chat", owners.URL, "token"},
		typing: target{"chat", owners.URL, "typing"}, presence: target{"presence", owners.URL, "pulse"},
		calls: &calls{video: true}}
	cfg.session = target{"session", owners.URL, "session-token"}
	cfg.calls.state.Store(&callSnapshot{true, true, time.Now().Add(time.Minute)})
	m := instruments()
	ctx, cancel := context.WithCancel(t.Context())
	s := &Server{ctx: ctx, stop: cancel, cfg: cfg, rpc: newRPC(cfg, nil, m), hub: newHub(m)}
	s.hub.available()
	e.Server = s
	srv := httptest.NewServer(s.Handler())
	t.Cleanup(func() {
		cancel()
		srv.Close()
		s.sockets.Wait()
		s.rpc.close()
	})
	e.ws = "ws" + strings.TrimPrefix(srv.URL, "http") + "/v1/events"
	return e
}

func (e *endpoint) open(t *testing.T, query string, h http.Header) *websocket.Conn {
	t.Helper()
	c, _, err := websocket.DefaultDialer.Dial(e.ws+query, h)
	if err != nil {
		t.Fatal(err)
	}
	c.SetReadDeadline(time.Now().Add(8 * time.Second))
	t.Cleanup(func() { c.Close() })
	return c
}

func sendFrame(t *testing.T, c *websocket.Conn, body string) {
	t.Helper()
	if err := c.WriteMessage(websocket.TextMessage, []byte(body)); err != nil {
		t.Fatal(err)
	}
}
func expectFrame(t *testing.T, c *websocket.Conn, want string) {
	t.Helper()
	var got, expected map[string]any
	if err := c.ReadJSON(&got); err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal([]byte(want), &expected); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(got, expected) {
		t.Fatalf("frame %v, want %v", got, expected)
	}
}
func expectClose(t *testing.T, c *websocket.Conn, code int) {
	t.Helper()
	_, _, err := c.ReadMessage()
	if !websocket.IsCloseError(err, code) {
		t.Fatalf("close %d expected, got %v", code, err)
	}
}

func TestBrowserNativeAndDuplicateHeaders(t *testing.T) {
	e := newTestServer(t)
	for _, tc := range []struct {
		h      http.Header
		reject int
		client string
	}{
		{nil, 0, "ios"},
		{http.Header{"Origin": {e.origin}}, 0, "web"},
		{http.Header{"Origin": {e.origin}, "X-Simplechat-Client": {"web"}}, 0, "web"},
		{http.Header{"Origin": {"https://native.test"}, "X-Simplechat-Client": {"ios"}}, 0, "ios"},
		{http.Header{"X-Simplechat-Client": {"web"}}, 403, ""},
		{http.Header{"Origin": {e.origin + ".invalid"}}, 403, ""},
		{http.Header{"Origin": {e.origin, e.origin}}, 400, ""},
		{http.Header{"X-Simplechat-Client": {"ios", "ios"}}, 403, ""},
		{http.Header{"X-Simplechat-Client": {"other"}}, 403, ""},
	} {
		if tc.reject != 0 {
			c, r, err := websocket.DefaultDialer.Dial(e.ws, tc.h)
			if err == nil {
				c.Close()
				t.Fatal("upgraded invalid headers")
			}
			if r == nil || r.StatusCode != tc.reject {
				t.Fatalf("wrong refusal %v", r)
			}
			r.Body.Close()
			continue
		}
		c := e.open(t, "?video=1", tc.h)
		sendFrame(t, c, `{"ticket":"valid"}`)
		expectFrame(t, c, `{"v":1,"type":"ready"}`)
		if e.client.Load() != tc.client {
			t.Fatal("wrong client binding")
		}
		c.Close()
	}
}

func TestMalformedAndRejectedFrames(t *testing.T) {
	e := newTestServer(t)
	for _, tc := range []struct {
		body string
		code int
	}{
		{"", 1008}, {`{}`, 1008}, {`{"ticket":"valid","extra":0}`, 1008},
		{`{"Ticket":"valid"}`, 1008}, {`{"ticket":false}`, 1008}, {`{"ticket":""}`, 1008},
		{`{"ticket":"stale"}`, 1008}, {`{"ticket":"` + strings.Repeat("ё", 1025) + `"}`, 1008},
		{strings.Repeat("x", 4097), 1009},
	} {
		c := e.open(t, "", nil)
		sendFrame(t, c, tc.body)
		expectClose(t, c, tc.code)
	}
	c := e.open(t, "", nil)
	if err := c.WriteMessage(websocket.BinaryMessage, []byte("ignored")); err != nil {
		t.Fatal(err)
	}
	expectClose(t, c, 1003)
	if e.cfg.stats["consume"].Load() != 1 {
		t.Fatal("malformed tickets reached Identity")
	}
	for _, bad := range []string{`{"v":1,"type":"pong"}`, `{"v":1,"type":"typing"}`, strings.Repeat("a", 4097)} {
		c := e.open(t, "?presence=1", nil)
		sendFrame(t, c, `{"ticket":"valid"}`)
		expectFrame(t, c, `{"v":1,"type":"ready","presence":true}`)
		sendFrame(t, c, bad)
		expectClose(t, c, 1008)
	}
}

func TestAuthorizedDeliveryAndRotation(t *testing.T) {
	e := newTestServer(t)
	c := e.open(t, "?calls=1&video=1&rooms=1&typing=1&presence=1", nil)
	sendFrame(t, c, `{"ticket":"valid"}`)
	expectFrame(t, c, `{"v":1,"type":"ready","calls":true,"video":true,"typing":true,"presence":true,"group_calls":true}`)
	// Disabling Calls after negotiation cannot change this socket.
	e.cfg.calls.state.Store(nil)
	id := e.identity.Account.String()
	chat := uuid.New().String()
	dispatch := func(msg string) { e.hub.dispatch(msg, trace.SpanContext{}) }
	dispatch("user:" + uuid.NewString())
	dispatch(chat + ":4") // not a member
	for _, kind := range []string{"user", "call", "room", "presence"} {
		dispatch(kind + ":" + id)
		expectFrame(t, c, `{"v":1,"type":"`+kind+`.changed"}`)
	}
	e.allowed.Store(true)
	dispatch(chat + ":9223372036854775807")
	expectFrame(t, c, fmt.Sprintf(`{"v":1,"type":"chat.changed","chat_id":%q,"last_event_seq":"9223372036854775807"}`, chat))
	e.generation.Store(2)
	dispatch(chat + ":5")
	expectClose(t, c, 1008)
	if e.cfg.stats["readers_checks"].Load() != 2 || e.cfg.stats["active_checks"].Load() != 8 {
		t.Fatal("skipped checks, or membership queried after rotation")
	}
}

func TestPrivateHintsStillCheckRightsBeforeFiltering(t *testing.T) {
	e := newTestServer(t)
	c := e.open(t, "", nil)
	sendFrame(t, c, `{"ticket":"valid"}`)
	expectFrame(t, c, `{"v":1,"type":"ready"}`)
	for _, kind := range []string{"room", "call", "presence", "user"} {
		e.hub.dispatch(kind+":"+e.identity.Account.String(), trace.SpanContext{})
	}
	expectFrame(t, c, `{"v":1,"type":"user.changed"}`)
	if e.cfg.stats["active_checks"].Load() != 5 {
		t.Fatal("capability filtering bypassed active")
	}
	e.activeStatus.Store(500)
	e.hub.dispatch("user:"+e.identity.Account.String(), trace.SpanContext{})
	expectClose(t, c, 1013)
}

func TestIdleCheckAndSubscriptionLoss(t *testing.T) {
	e := newTestServer(t)
	dial := func() *websocket.Conn {
		c := e.open(t, "", nil)
		sendFrame(t, c, `{"ticket":"valid"}`)
		return c
	}
	c := dial()
	expectFrame(t, c, `{"v":1,"type":"ready"}`)
	e.generation.Store(2)
	expectClose(t, c, 1008)
	e.generation.Store(1)
	c = dial()
	expectFrame(t, c, `{"v":1,"type":"ready"}`)
	e.hub.interrupt()
	expectClose(t, c, 1013)
	expectClose(t, dial(), 1013)
	e.hub.available()
	expectFrame(t, dial(), `{"v":1,"type":"ready"}`)
}

func TestFirstFrameDeadline(t *testing.T) {
	e := newTestServer(t)
	expectClose(t, e.open(t, "", nil), 1013)
	if e.cfg.stats["consume"].Load() != 0 {
		t.Fatal("consumed missing ticket")
	}
}

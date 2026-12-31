package worker

import (
	"bytes"
	"context"
	"crypto/aes"
	"crypto/cipher"
	"crypto/ecdh"
	"crypto/rand"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/google/uuid"

	"simplechat/notifications/internal/core"
	"simplechat/notifications/internal/push"
)

type appleFunc func(context.Context, uuid.UUID, string, push.Payload) push.Outcome

func (f appleFunc) Send(ctx context.Context, id uuid.UUID, token string, p push.Payload) push.Outcome {
	return f(ctx, id, token, p)
}

type webFunc func(context.Context, push.Subscription, string, push.Payload, int) push.Outcome

func (f webFunc) Send(ctx context.Context, s push.Subscription, key string, p push.Payload, ttl int) push.Outcome {
	return f(ctx, s, key, p, ttl)
}

func newService(t *testing.T) *core.Service {
	t.Helper()
	key := make([]byte, 32)
	rand.Read(key)
	block, err := aes.NewCipher(key)
	if err != nil {
		t.Fatal(err)
	}
	aead, err := cipher.NewGCM(block)
	if err != nil {
		t.Fatal(err)
	}
	start := time.Now().Add(-48 * time.Hour)
	s := &core.Service{Key: aead, Policy: push.Policy{EnabledSince: &start}}
	t.Cleanup(s.Close)
	return s
}

func subscription(t *testing.T) push.Subscription {
	t.Helper()
	key, err := ecdh.P256().GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	auth := make([]byte, 16)
	rand.Read(auth)
	b64 := base64.RawURLEncoding
	return push.Subscription{Endpoint: "https://fcm.googleapis.com/fcm/send/secret", P256dh: b64.EncodeToString(key.PublicKey().Bytes()), Auth: b64.EncodeToString(auth)}
}

func TestRetryDelay(t *testing.T) {
	for attempt, base := range []int{10, 20, 40, 80} {
		for _, minimum := range []int{0, 42, 900} {
			low := time.Duration(minimum+base) * time.Second
			out := push.Outcome{Retry: true, MinimumDelay: minimum}
			if got := retryDelay(out, attempt+1); got < low || got >= low+low/10 {
				t.Fatalf("bad retry %d: %s", attempt+1, got)
			}
		}
	}
	if retryDelay(push.Outcome{Retry: true}, 5) != 0 || retryDelay(push.Outcome{}, 1) != 0 {
		t.Fatal("retried a permanent failure")
	}
}

func TestSendAuthenticatesDeviceAndChannel(t *testing.T) {
	s := newService(t)
	ctx := t.Context()
	l := lease{job: uuid.New(), device: uuid.New(), channel: "apns"}
	token := bytes.Repeat([]byte{0xab}, 32)
	sub := subscription(t)
	sent := 0
	d := delivery{Service: s, apple: appleFunc(func(c context.Context, id uuid.UUID, got string, p push.Payload) push.Outcome {
		sent++
		_, bounded := c.Deadline()
		if id != l.job || got != hex.EncodeToString(token) || p["kind"] != "message" || !bounded {
			t.Fatal("bad Apple request")
		}
		return push.Outcome{}
	}), web: webFunc(func(c context.Context, got push.Subscription, key string, p push.Payload, ttl int) push.Outcome {
		sent++
		_, bounded := c.Deadline()
		if got != sub || key != "original" || p["kind"] != "message" || ttl != 300 || !bounded {
			t.Fatal("bad Web request")
		}
		return push.Outcome{}
	})}
	row := &destination{candidate: &candidate{created: time.Now(), encrypted: s.Seal(token, l.device[:]), keyID: "original"}, payload: push.Payload{"kind": "message"}}
	check := func(expected string) {
		t.Helper()
		if got := d.send(ctx, l, row); got.Error != expected {
			t.Fatalf("expected %q, got %+v", expected, got)
		}
	}
	check("")
	l.channel = "web"
	check("invalid_ciphertext")
	row.encrypted = s.Seal(sub.Encode(), append([]byte("web:"), l.device[:]...))
	check("")
	l.device = uuid.New()
	check("invalid_ciphertext")
	row.created = time.Now().Add(-25 * time.Hour)
	check("expired")
	if sent != 2 {
		t.Fatal("sent despite invalid or stale device")
	}
}

// The mock RPC uses a real loopback socket. In pg_temp tests there is one
// connection, so a held transaction here would also block concurrent changes.
func mockOwners(t *testing.T, s *core.Service, handler func(path string, body map[string]any) any) {
	t.Helper()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if s.DB.Stat().AcquiredConns() != 0 {
			t.Error("connection held across RPC")
		}
		var body map[string]any
		if r.Method != "POST" || r.Header.Get("X-Internal-Token") != strings.Repeat("i", 32) || json.NewDecoder(r.Body).Decode(&body) != nil {
			t.Error("bad push query")
			w.WriteHeader(400)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		if err := json.NewEncoder(w).Encode(handler(strings.TrimPrefix(r.URL.Path, "/internal/push/"), body)); err != nil {
			t.Error(err)
		}
	}))
	t.Cleanup(server.Close)
	for _, service := range []string{"IDENTITY", "CHAT", "SESSION", "CALLS"} {
		t.Setenv("SIMPLECHAT_"+service+"_URL", server.URL)
	}
	t.Setenv("SIMPLECHAT_WEB_ORIGIN", "https://localhost")
	t.Setenv("SIMPLECHAT_SESSION_OWNER", "identity")
	t.Setenv("SIMPLECHAT_INTERNAL_TOKEN", strings.Repeat("i", 32))
	t.Setenv("SIMPLECHAT_VOIP_RPC_KEY", strings.Repeat("v", 32))
	t.Setenv("SIMPLECHAT_WEB_CALL_RPC_KEY", strings.Repeat("w", 32))
	var err error
	s.RPC, err = core.NewClient()
	if err != nil {
		t.Fatal(err)
	}
}

func TestPostgresIOSVisibility(t *testing.T) {
	s := testDB(t, false)
	ctx := t.Context()
	id, sid := register(t, s, "apns")
	l := takeOne(t, s, "apns")
	chat := uuid.New()
	var sessions, projections atomic.Int32
	mockOwners(t, s, func(path string, body map[string]any) any {
		switch path {
		case "session":
			if body["session_id"] != sid.String() || body["client"] != "ios" || body["generation"] != nil {
				t.Error("not a passive iOS visibility check")
			}
			return sessions.Add(1) != 1
		case "message":
			if body["detailed"] != false || body["membership_id"] == nil || body["message_id"] == nil {
				t.Error("bad projection query")
			}
			if projections.Add(1) == 1 {
				return nil
			}
			return map[string]any{"chat_id": chat, "content": nil}
		}
		t.Error("unexpected RPC")
		return nil
	})
	sent := 0
	d := delivery{Service: s, apple: appleFunc(func(_ context.Context, job uuid.UUID, _ string, p push.Payload) push.Outcome {
		sent++
		if s.DB.Stat().AcquiredConns() != 0 || job != l.job || p["kind"] != "message" || p["chat_id"] != chat.String() || p["preview"] != nil {
			t.Fatal("unexpected send")
		}
		return push.Outcome{}
	})}
	for i, want := range []string{"cancelled", "cancelled", "accepted"} {
		if i > 0 {
			enqueue(t, s, id)
			l = takeOne(t, s, "apns")
		}
		if got, err := d.attempt(ctx, l); err != nil || got != want {
			t.Fatalf("attempt %d: %q, %v", i, got, err)
		}
		count(t, s, "push_jobs", 0)
	}
	if sessions.Load() != 3 || projections.Load() != 2 || sent != 1 {
		t.Fatal("invalid visibility checks")
	}
}

func TestPostgresWebSettingsRace(t *testing.T) {
	s := testDB(t, false)
	ctx := t.Context()
	id, _ := register(t, s, "web")
	execSQL(t, s, "UPDATE push_devices SET web_mode='full'")
	l := takeOne(t, s, "web")
	var calls atomic.Int32
	mockOwners(t, s, func(path string, body map[string]any) any {
		if path == "session" {
			return true
		}
		if path != "message" {
			t.Error("wrong operation")
		}
		if calls.Add(1) == 1 {
			if body["detailed"] != true {
				t.Error("expected first full query")
			}
			// A concurrent opt-out must win even if the RPC returns private text.
			if _, err := s.DB.Exec(ctx, `UPDATE push_devices SET web_mode='hidden'; UPDATE web_push_state SET revision='new'`); err != nil {
				t.Error(err)
			}
			return map[string]any{"chat_id": uuid.New(), "content": map[string]string{"text": "private"}}
		}
		if body["detailed"] != false {
			t.Error("stale preview queried again")
		}
		return map[string]any{"chat_id": uuid.New(), "content": nil}
	})
	sent := 0
	d := delivery{Service: s, web: webFunc(func(_ context.Context, _ push.Subscription, key string, p push.Payload, ttl int) push.Outcome {
		sent++
		if s.DB.Stat().AcquiredConns() != 0 || key != "active" || ttl != 300 || p["revision"] != "new" || p["binding_id"] != id.String() || p["title"] != nil || p["body"] != nil {
			t.Fatal("wrong web notification")
		}
		return push.Outcome{}
	})}
	if result, err := d.attempt(ctx, l); err != nil || result != "accepted" || sent != 1 || calls.Load() != 2 {
		t.Fatal("expected one safe retry", result, err)
	}
	enqueue(t, s, id)
	execSQL(t, s, "UPDATE push_devices SET web_security_since=now()")
	if result, err := d.attempt(ctx, takeOne(t, s, "web")); err != nil || result != "cancelled" || sent != 1 || calls.Load() != 2 {
		t.Fatal("disabled category not suppressed", result, err)
	}
}

func TestPostgresDispatchRespectsCapacity(t *testing.T) {
	s := testDB(t, false)
	id, sid := register(t, s, "apns")
	execSQL(t, s, "UPDATE push_devices SET preview_version=1")
	execSQL(t, s, `UPDATE push_jobs SET message_id=NULL,membership_seq=9,available_at=now()-interval '1 minute'`)
	execSQL(t, s, "INSERT INTO push_jobs(device_id,event_id) VALUES($1,17)", id)
	var sessions atomic.Int32
	mockOwners(t, s, func(path string, body map[string]any) any {
		switch path {
		case "session":
			sessions.Add(1)
			return true
		case "membership":
			if body["membership_seq"] != float64(9) || body["membership_id"] == nil {
				t.Error("missing membership target")
			}
			return map[string]any{"chat_id": uuid.New(), "content": nil}
		case "security":
			if body["session_id"] != sid.String() || body["event_id"] != float64(17) || body["client"] != "ios" {
				t.Error("wrong security target")
			}
			return map[string]any{"login": true, "content": nil}
		}
		t.Error("unexpected RPC")
		return nil
	})
	sent := make(chan any)
	resume := make(chan struct{}, 1)
	d := delivery{Service: s, apple: appleFunc(func(ctx context.Context, _ uuid.UUID, _ string, p push.Payload) push.Outcome {
		select {
		case sent <- p["kind"]:
			select {
			case <-resume:
			case <-ctx.Done():
			}
		case <-ctx.Done():
		}
		return push.Outcome{}
	})}
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	stopped := make(chan struct{})
	go func() {
		defer close(stopped)
		d.dispatch(ctx, "apns", 1)
	}()
	defer func() {
		cancel()
		<-stopped
	}()
	for i, want := range []string{"membership", "security"} {
		select {
		case got := <-sent:
			if got != want {
				t.Fatalf("got %v, want %s", got, want)
			}
		case <-ctx.Done():
			t.Fatalf("no %s alert", want)
		}
		// With the sole provider slot busy, a later job must not be leased.
		count(t, s, "push_jobs WHERE lease IS NOT NULL", 1)
		count(t, s, "push_jobs WHERE attempts=0", 1-i)
		resume <- struct{}{}
	}
	if sessions.Load() != 1 {
		t.Error("security checks belong to the Identity projection")
	}
}

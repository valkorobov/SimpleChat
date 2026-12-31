package core

import (
	"bytes"
	"crypto/aes"
	"crypto/cipher"
	"crypto/ecdh"
	"crypto/rand"
	"encoding/base64"
	"strings"
	"testing"

	"github.com/google/uuid"

	"simplechat/notifications/internal/push"
)

func settings(t *testing.T, owner string) {
	t.Helper()
	for name, value := range map[string]string{
		"SESSION_OWNER":    owner,
		"INTERNAL_TOKEN":   strings.Repeat("i", 32),
		"VOIP_RPC_KEY":     strings.Repeat("v", 32),
		"WEB_CALL_RPC_KEY": strings.Repeat("c", 32),
		"SESSION_RPC_KEY":  strings.Repeat("s", 32),
		"WEB_ORIGIN":       "https://web.test",
		"SESSION_URL":      "https://session.test",
		"IDENTITY_URL":     "https://identity.test",
		"CHAT_URL":         "https://chat.test",
		"CALLS_URL":        "https://calls.test",
	} {
		t.Setenv("SIMPLECHAT_"+name, value)
	}
}

func testClient(t *testing.T, owner string) *Client {
	t.Helper()
	settings(t, owner)
	c, err := NewClient()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(c.Close)
	if c.internalKey != setting("INTERNAL_TOKEN") || c.voipKey != setting("VOIP_RPC_KEY") ||
		c.webCallKey != setting("WEB_CALL_RPC_KEY") || c.sessionKey != setting("SESSION_RPC_KEY") {
		t.Fatal("wrong credential mapping")
	}
	return c
}

func TestResolverSettings(t *testing.T) {
	settings(t, "")
	t.Setenv("SIMPLECHAT_SESSION_RPC_KEY", "")
	t.Setenv("SIMPLECHAT_WEB_ORIGIN", "")
	c, err := NewClient()
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	if c.resolver != "identity" || c.webOrigin != "https://localhost" {
		t.Fatal("unexpected legacy defaults")
	}

	settings(t, "session")
	for _, tc := range []struct{ name, value string }{
		{"SESSION_OWNER", "chat"},
		{"SESSION_RPC_KEY", ""},
		{"SESSION_RPC_KEY", strings.Repeat("i", 32)},
		{"VOIP_RPC_KEY", strings.Repeat("c", 32)},
		{"WEB_CALL_RPC_KEY", strings.Repeat("x", 31)},
		{"INTERNAL_TOKEN", strings.Repeat("a", 32) + "\n"},
		{"WEB_ORIGIN", "http://web.test"},
		{"WEB_ORIGIN", "https://user@web.test"},
		{"SESSION_URL", "https://session.test/path"},
		{"IDENTITY_URL", "https://identity.test?foo=bar"},
		{"CHAT_URL", ""},
		{"CALLS_URL", "file:///tmp"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv("SIMPLECHAT_"+tc.name, tc.value)
			if c, err := NewClient(); c != nil || err == nil {
				t.Fatal("unexpectedly accepted invalid RPC setting")
			}
		})
	}
}

func TestNewRejectsInvalidSettingsBeforeConnection(t *testing.T) {
	settings(t, "identity")
	for name, value := range map[string]string{
		"SERVICE": "notifications", "PUSH_KEY": strings.Repeat("12", 32), "DLQ_KEY": strings.Repeat("34", 32),
		"APNS_ENVIRONMENT": "", "APNS_TEAM_ID": "", "APNS_KEY_ID": "", "APNS_BUNDLE_ID": "", "APNS_KEY_FILE": "",
		"WEB_PUSH_MODE": "off", "DATABASE_URL": "postgres://other@localhost/notifications_db",
	} {
		t.Setenv("SIMPLECHAT_"+name, value)
	}
	for _, tc := range []struct{ name, value, reason string }{
		{"SERVICE", "chat", "invalid Notifications service"},
		{"PUSH_KEY", "invalid", "invalid Notifications storage key"},
		{"DLQ_KEY", "abcd", "invalid Notifications DLQ key"},
		{"APNS_ENVIRONMENT", "sandbox", "invalid APNs configuration"},
		{"DATABASE_URL", "postgres://other@localhost/notifications_db", "invalid Notifications database configuration"},
		{"DATABASE_URL", "postgres://sc_notifications@localhost/identity_db", "invalid Notifications database configuration"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv("SIMPLECHAT_"+tc.name, tc.value)
			if s, err := New(t.Context(), nil); s != nil || err == nil || err.Error() != tc.reason {
				t.Fatal("wrong startup error", err)
			}
		})
	}
}

func TestSubscriptionBinding(t *testing.T) {
	block, err := aes.NewCipher(make([]byte, 32))
	if err != nil {
		t.Fatal(err)
	}
	box, err := cipher.NewGCM(block)
	if err != nil {
		t.Fatal(err)
	}
	s := Service{Key: box}
	priv, err := ecdh.P256().GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	sub := push.Subscription{
		Endpoint: "https://fcm.googleapis.com/push/synthetic",
		P256dh:   base64.RawURLEncoding.EncodeToString(priv.PublicKey().Bytes()),
		Auth:     base64.RawURLEncoding.EncodeToString(make([]byte, 16)),
	}
	id := uuid.New()
	aad := append([]byte("web:"), id[:]...)
	sealed := s.Seal(sub.Encode(), aad)
	if bytes.Contains(sealed, []byte(sub.Endpoint)) || bytes.Equal(sealed, s.Seal(sub.Encode(), aad)) {
		t.Fatal("subscription exposed in cleartext or nonce reused")
	}
	if got, err := s.Subscription(id, sealed); err != nil || got != sub {
		t.Fatal("cannot read stored subscription", err)
	}
	if _, err := s.Subscription(uuid.New(), sealed); err == nil {
		t.Fatal("subscription accepted for another registration")
	}
	sealed[len(sealed)-1] ^= 1
	for _, bad := range [][]byte{sealed, sealed[:2], s.Seal([]byte("null"), aad)} {
		if _, err := s.Subscription(id, bad); err == nil {
			t.Fatal("invalid subscription accepted")
		}
	}
}

func TestCallPilotAndChannelSignals(t *testing.T) {
	id := uuid.New()
	s := Service{signals: map[string]chan struct{}{"apns": make(chan struct{}, 1), "web": make(chan struct{}, 1)}}
	if s.Calls(id) {
		t.Fatal("calls enabled by default")
	}
	s.callEnabled = true
	if !s.Calls(id) {
		t.Fatal("global calls rollout disabled")
	}
	s.accounts = map[uuid.UUID]bool{id: true}
	if !s.Calls(id) || s.Calls(uuid.New()) {
		t.Fatal("unexpected calls pilot")
	}
	s.Wake("apns")
	s.Wake("apns")
	if len(s.Ready("apns")) != 1 || len(s.Ready("web")) != 0 {
		t.Fatal("dispatcher notifications should coalesce per channel")
	}
}

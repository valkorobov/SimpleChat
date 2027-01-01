package core

import (
	"fmt"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestLimitsRefillAndBoundedKeys(t *testing.T) {
	b, err := newBuckets("TEST", 2)
	if err != nil {
		t.Fatal(err)
	}
	start := time.Unix(1, 0)
	for _, want := range []int{0, 0, 30} {
		if got := b.charge("actor", start); got != want {
			t.Fatalf("wait %d want %d", got, want)
		}
	}
	if b.charge("actor", start.Add(29500*time.Millisecond)) != 1 || b.charge("actor", start.Add(30*time.Second)) != 0 {
		t.Fatal("incorrect refill")
	}
	for i := range 2048 {
		b.charge(fmt.Sprint(i), start)
	}
	if len(b.entries) != 2048 || b.charge("actor", start.Add(30*time.Second)) != 0 {
		t.Fatal("missing LRU eviction")
	}
}

func TestConcurrentAdmission(t *testing.T) {
	b, err := newBuckets("TEST", 30)
	if err != nil {
		t.Fatal(err)
	}
	var admitted atomic.Int32
	var g sync.WaitGroup
	now := time.Now()
	for range 200 {
		g.Go(func() {
			if b.charge("actor", now) == 0 {
				admitted.Add(1)
			}
		})
	}
	g.Wait()
	if admitted.Load() != 30 {
		t.Fatalf("unexpected admissions %d", admitted.Load())
	}
}

func TestConfigurationRejectsUnsafeBindings(t *testing.T) {
	t.Setenv("SIMPLECHAT_SERVICE", "profile")
	t.Setenv("SIMPLECHAT_DLQ_KEY", strings.Repeat("01", 32))
	t.Setenv("SIMPLECHAT_PROFILE_RPC_KEY", profileKey)
	t.Setenv("SIMPLECHAT_SESSION_RPC_KEY", sessionKey)
	t.Setenv("SIMPLECHAT_SESSION_OWNER", "session")
	t.Setenv("SIMPLECHAT_DATABASE_URL", "postgresql://sc_profile@db/profile_db")
	for name, value := range map[string]string{
		"WEB_ORIGIN":                "https://example.test/invalid",
		"SESSION_RPC_KEY":           profileKey,
		"SESSION_OWNER":             "chat",
		"IDENTITY_URL":              "http://user@identity",
		"PROFILE_RPC_KEY":           "invalid",
		"LOOKUP_PER_MINUTE":         "0",
		"ACCOUNT_LOOKUP_PER_MINUTE": "100001",
	} {
		t.Run(name, func(t *testing.T) {
			t.Setenv("SIMPLECHAT_"+name, value)
			if s, err := NewService(nil); err == nil {
				s.Close()
				t.Fatal("invalid configuration accepted")
			}
		})
	}
	for name, value := range map[string]string{
		"SERVICE":      "identity",
		"DLQ_KEY":      "bad",
		"DATABASE_URL": "postgresql://sc_profile@db/identity_db",
	} {
		t.Run(name, func(t *testing.T) {
			t.Setenv("SIMPLECHAT_"+name, value)
			if s, err := New(t.Context(), nil); err == nil {
				s.Close()
				t.Fatal("invalid configuration accepted")
			}
		})
	}
}

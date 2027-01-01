package main

import (
	"bytes"
	"strings"
	"testing"
)

func TestDLQShowDoesNotNeedDatabaseOrIdentity(t *testing.T) {
	t.Setenv("SIMPLECHAT_SERVICE", "profile")
	t.Setenv("SIMPLECHAT_DLQ_KEY", strings.Repeat("a3", 32))
	t.Setenv("SIMPLECHAT_DATABASE_URL", "invalid")
	t.Setenv("SIMPLECHAT_PROFILE_RPC_KEY", "")
	args := []string{"dlq", "show", "profile.directory.v1", "2", "7"}
	s, err := serviceForCommand(t.Context(), nil, args)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	if s.DB != nil || s.RPC != nil || !bytes.Equal(s.DLQKey, bytes.Repeat([]byte{0xa3}, 32)) {
		t.Fatal("expected only the Profile DLQ key")
	}
	for _, cmd := range [][]string{nil, {"dlq", "replay", "profile.directory.v1", "2", "7"}} {
		if _, err := serviceForCommand(t.Context(), nil, cmd); err == nil {
			t.Fatal("accepted invalid database settings for server or replay")
		}
	}
	for name, value := range map[string]string{"SIMPLECHAT_SERVICE": "chat", "SIMPLECHAT_DLQ_KEY": "bad"} {
		t.Run(name, func(t *testing.T) {
			t.Setenv(name, value)
			if _, err := serviceForCommand(t.Context(), nil, args); err == nil {
				t.Fatal("invalid Profile DLQ binding")
			}
		})
	}
}

//go:build realtimecheck

package events

import (
	"bytes"
	"encoding/hex"
	"fmt"
	"os"
	"testing"

	"github.com/google/uuid"
)

// TestReplayFixture produces a valid encrypted test letter for the isolated
// rollout check. Real infrastructure errors must never be routed to the DLQ.
func TestReplayFixture(t *testing.T) {
	room, err := uuid.Parse(os.Getenv("LOAD_REALTIME_ROOM"))
	if err != nil {
		t.Fatal("missing test chat")
	}
	key, err := hex.DecodeString(os.Getenv("LOAD_REALTIME_KEY"))
	if err != nil {
		t.Fatal("invalid test key")
	}
	event := record(chat, "chat.changed", `{"seq":9223372036854775807}`)
	event.Key = []byte(room.String())
	event.Value = bytes.ReplaceAll(event.Value, []byte(id), event.Key)
	encrypted, err := seal(t.Context(), key, event, 3, "handler_failed")
	if err != nil {
		t.Fatal(err)
	}
	fmt.Printf("fixture=%s\n", encrypted.Value)
}

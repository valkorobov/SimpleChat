package jobs

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"github.com/google/uuid"
	"strings"
	"testing"
	"time"
)

func TestCommandContracts(t *testing.T) {
	upload := uuid.New()
	valid := func(kind, fields string) json.RawMessage {
		t.Helper()
		id, payload, err := normalize(kind, []byte(fmt.Sprintf(`{"upload_id":"%s",%s}`, upload, fields)))
		if err != nil || id != upload {
			t.Fatal(kind, err)
		}
		return payload
	}
	valid("media.process", `"kind":"photo","mime":"image/jpeg","suffix":".jpg","size":1`)
	valid("media.process", `"kind":"file","mime":"application/octet-stream","suffix":"","size":104857600`)
	valid("media.copy", fmt.Sprintf(`"source_id":"%s","preview":false,"size":4`, uuid.New()))
	raw := valid("media.delete", `"private":false,"incoming":true,"_cleanup_after":"internal","extra":"untrusted"`)
	if bytes.Contains(raw, []byte("_cleanup_after")) || bytes.Contains(raw, []byte("extra")) {
		t.Fatal("untrusted delete fields persisted")
	}
	bad := map[string][]string{
		"media.process": {
			`"kind":"video","suffix":".mp4","mime":"video/mp4","size":0`,
			`"kind":"video","suffix":".mp4","mime":"video/mp4","size":104857601`,
			`"kind":"video","suffix":".mp4","mime":"video/mp4","size":"42"`,
			`"kind":"video","suffix":".mp4","mime":"video/mp4","size":true`,
			`"kind":"file","suffix":"../../","mime":"x","size":23`,
			`"kind":"voice","suffix":".webm","mime":"` + strings.Repeat("x", 129) + `","size":23`,
			`"kind":"file","suffix":null,"mime":"x","size":1`,
			`"kind":"bogus","suffix":"","mime":"x","size":1`,
		},
		"media.delete": {`"private":1,"incoming":false`, `"private":false`, `"private":null,"incoming":true`},
		"media.copy":   {`"preview":true,"size":3`, `"source_id":"id","size":3,"preview":"yes"`},
		"media.ready":  {`"private":true,"incoming":true`},
	}
	for kind, fields := range bad {
		for _, field := range fields {
			raw := fmt.Sprintf(`{"upload_id":"%s",%s}`, upload, field)
			if _, _, err := normalize(kind, []byte(raw)); !errors.Is(err, ErrCommand) {
				t.Errorf("accepted %s %s", kind, field)
			}
		}
	}
}

func TestMergeDeleteRetainsLateCleanup(t *testing.T) {
	before := json.RawMessage(`{"private":true,"incoming":false,"_cleanup_after":"lease"}`)
	command := json.RawMessage(`{"private":false,"incoming":true}`)
	for _, want := range []bool{true, false} {
		after, changed, err := mergeDelete(before, command)
		var v deletion
		if err != nil || changed != want || json.Unmarshal(after, &v) != nil || !*v.Private || !*v.Incoming || v.Cleanup != "lease" {
			t.Fatal("lost cleanup", err, string(after))
		}
		before = after
	}
}

func TestCoalescingWake(t *testing.T) {
	signal := make(Signal, 1)
	signal.Clear()
	signal.Notify()
	signal.Notify()
	signal.Wait(t.Context(), "media", time.Second)
	if len(signal) != 0 {
		t.Fatal("stale wakeup")
	}
}

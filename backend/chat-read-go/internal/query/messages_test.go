package query

import (
	"encoding/json"
	"reflect"
	"strings"
	"testing"
	"time"
)

func TestMessagePermissions(t *testing.T) {
	for _, tc := range []struct {
		name, kind, forward, actor, senderRole string
		access                                 messageAccess
		edit, delete                           bool
	}{
		{"own text", "text", "", "me", "", messageAccess{}, true, true},
		{"blocked", "text", "", "me", "", messageAccess{blocked: true}, false, true},
		{"forward", "text", "Author", "me", "", messageAccess{}, false, true},
		{"sticker", "sticker", "", "me", "", messageAccess{}, false, true},
		{"voice", "voice", "", "me", "", messageAccess{}, false, true},
		{"direct", "text", "", "other", "", messageAccess{}, false, false},
		{"member", "text", "", "other", "member", messageAccess{group: true, role: "member"}, false, false},
		{"owner", "text", "", "other", "admin", messageAccess{group: true, role: "owner"}, false, true},
		{"admin vs owner", "text", "", "other", "owner", messageAccess{group: true, role: "admin"}, false, false},
		{"admin vs admin", "text", "", "other", "admin", messageAccess{group: true, role: "admin"}, false, false},
		{"admin vs member", "text", "", "other", "member", messageAccess{group: true, role: "admin"}, false, true},
		{"admin vs former member", "text", "", "other", "", messageAccess{group: true, role: "admin"}, false, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			row := messageRow{sender: "me", clientID: "client", kind: tc.kind, forwardAuthor: tc.forward}
			var extra messageExtras
			if tc.senderRole != "" {
				extra.roles = map[string]string{"me": tc.senderRole}
			}
			got := row.view(tc.actor, "chat", tc.access, extra)
			if got.CanEdit != tc.edit || got.CanDelete != tc.delete {
				t.Errorf("edit=%t delete=%t", got.CanEdit, got.CanDelete)
			}
			if (got.ClientID != "") != (tc.actor == row.sender) {
				t.Errorf("client_message_id=%q", got.ClientID)
			}
		})
	}
}

func TestMessageReplyPreview(t *testing.T) {
	prefix := strings.Repeat("😀я", 80)
	for _, tc := range []struct{ kind, text, want, wireKind string }{
		{"text", prefix + "x", prefix, "text"},
		{"sticker", "", "", "sticker"},
		{"voice", "", "Голосовое сообщение", "file"},
	} {
		row := messageRow{kind: tc.kind, text: tc.text}
		got := row.preview(nil)
		if got.Text == nil || *got.Text != tc.want || got.Kind != tc.wireKind {
			t.Errorf("invalid %s reply preview: %+v", tc.kind, got)
		}
	}
}

func TestDeletedMessageAndReplyDoNotExposeMetadata(t *testing.T) {
	deleted := time.Date(2026, 1, 1, 0, 0, 0, 120000000, time.UTC)
	row := messageRow{
		id: "copy", sender: "author", clientID: "client", kind: "voice", replyID: "reply",
		createdSeq: 1, updatedSeq: 9007199254740993, version: 2, createdAt: deleted.Add(-time.Hour),
		deletedAt: &deleted, forwardAuthor: "Old name", mentions: []mention{},
	}
	extra := messageExtras{
		authors:   map[string]*peer{"author": {DisplayName: "Name"}},
		replies:   map[string]*messageRow{"reply": {text: "private"}},
		reactions: map[string][]reaction{"copy": {{Emoji: "like", Count: 1}}},
	}
	got := row.view("other", "chat", messageAccess{group: true, role: "owner"}, extra)
	assertMessageJSON(t, got, `{
        "message_id":"copy", "chat_id":"chat", "sender_id":"author",
        "kind":"file", "text":"", "content_version":2, "created_seq":"1", "updated_seq":"9007199254740993",
        "created_at":"2025-12-31T23:00:00.120000Z", "deleted_at":"2026-01-01T00:00:00.120000Z",
        "mentions":[], "reactions":[], "can_edit":false, "can_delete":false
    }`)
	assertMessageJSON(t, row.preview(extra.authors["author"]), `{
        "message_id":"copy", "created_seq":"1", "updated_seq":"9007199254740993",
        "deleted_at":"2026-01-01T00:00:00.120000Z"
    }`)
}

func TestForwardedVoiceUsesFileContract(t *testing.T) {
	row := messageRow{
		id: "copy", sender: "author", clientID: "private", kind: "voice", assetID: "asset",
		createdSeq: 1, updatedSeq: 2, version: 1, createdAt: time.Unix(0, 0),
		forwardAuthor: "Source", mentions: []mention{},
	}
	extra := messageExtras{
		files:     map[string]*attachment{"asset": {ID: "asset", Name: "name", MIME: "audio/mp4", Size: 400, Voice: true, Waveform: []int{1, 2}}},
		reactions: map[string][]reaction{"copy": {{Emoji: "like", Count: 1, Mine: true}}},
	}
	assertMessageJSON(t, row.view("other", "chat", messageAccess{}, extra), `{
        "message_id":"copy", "chat_id":"chat", "sender_id":"author",
        "kind":"file", "text":"", "content_version":1, "created_seq":"1", "updated_seq":"2",
        "created_at":"1970-01-01T00:00:00Z", "forwarded_from":{"author_display_name":"Source"},
        "attachment":{"asset_id":"asset", "name":"name", "mime":"audio/mp4", "size":400,
                      "has_preview":false, "voice":true, "waveform":[1,2]},
        "mentions":[], "reactions":[{"emoji_id":"like","count":1,"mine":true}],
        "can_edit":false, "can_delete":false
    }`)
}

func assertMessageJSON(t *testing.T, item any, want string) {
	t.Helper()
	raw, err := json.Marshal(item)
	if err != nil {
		t.Fatal(err)
	}
	var a, b Record
	if err := json.Unmarshal(raw, &a); err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal([]byte(want), &b); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(a, b) {
		t.Errorf("got %s, want %s", raw, want)
	}
}

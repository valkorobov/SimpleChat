package query

import (
	"encoding/json"
	"testing"
)

func TestSnapshotReuseRequiresCurrentMembershipAndVersion(t *testing.T) {
	item := snapshotItem{ChatID: "chat", MembershipID: "member", Peer: &peer{}, LastEventSeq: 8, LastReadSeq: 3}
	previews := map[string]bool{"member": true}
	for _, known := range []map[string]Version{
		nil,
		{"old-membership": {"chat", 8, 3}},
		{"member": {"other-chat", 8, 3}},
		{"member": {"chat", 7, 3}},
		{"member": {"chat", 8, 2}},
	} {
		item.checkReuse(known, previews, true)
		if item.reuseCount || item.reusePreview {
			t.Errorf("reused stale version %v", known)
		}
	}
}

func TestSnapshotReuseOnVersionMatch(t *testing.T) {
	known := map[string]Version{"member": {"chat", 8, 3}}
	for _, tc := range []struct {
		name        string
		peer        *peer
		saved       bool
		v2          bool
		cached      bool
		wantPreview bool
	}{
		{"v1 always refreshes previews", &peer{}, false, false, true, false},
		{"uncached direct", &peer{}, false, true, false, false},
		{"direct", &peer{}, false, true, true, true},
		{"saved", nil, true, true, true, true},
		{"group must refresh author", nil, false, true, true, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			item := snapshotItem{ChatID: "chat", MembershipID: "member", LastEventSeq: 8, LastReadSeq: 3, Peer: tc.peer, Saved: tc.saved}
			item.checkReuse(known, map[string]bool{"member": tc.cached}, tc.v2)
			if !item.reuseCount || item.reusePreview != tc.wantPreview {
				t.Fatalf("reuse count=%t, preview=%t", item.reuseCount, item.reusePreview)
			}
		})
	}
}

func TestSnapshotCompactWireFormat(t *testing.T) {
	item := snapshotItem{
		ChatID: "chat", MembershipID: "member", CreatedAt: "2026-01-02T03:04:05Z",
		Peer: &peer{AccountID: "user", Username: "name", DisplayName: "Name"}, Title: "Name",
		MembersCount: 2, Role: "member", Hidden: true, Blocked: true, blockedByPeer: true,
		ReadReceipts: []snapshotSpan{{AfterSeq: 1, ThroughSeq: 5}},
	}
	const prefix = `[["chat","member","user","2026-01-02T03:04:05Z",0,0,null,null,2,"member",null,false,true,false,false,true,[{"after_seq":1,"through_seq":5}],false],{"account_id":"user","username":"name","display_name":"Name"},null,`
	for _, tc := range []struct {
		count, preview bool
		suffix         string
	}{
		{false, false, `0,null]`},
		{true, false, `null,null]`},
		{true, true, `null,"reuse"]`},
	} {
		item.reuseCount, item.reusePreview = tc.count, tc.preview
		got, err := json.Marshal(item.compact())
		if err != nil {
			t.Fatal(err)
		}
		if string(got) != prefix+tc.suffix {
			t.Errorf("unexpected v2 row %s", got)
		}
	}
}

func TestPreviewText(t *testing.T) {
	for kind, want := range map[string]string{
		"photo": "Фото", "file": "Файл", "video": "Видео",
		"voice": "Голосовое сообщение", "sticker": "Стикер", "text": "",
	} {
		if got := previewText(kind, "", false); got != want {
			t.Errorf("preview for %s = %q, want %q", kind, got, want)
		}
		if got := previewText(kind, "Подпись", false); got != "Подпись" {
			t.Errorf("lost %s caption: %q", kind, got)
		}
		if got := previewText(kind, "", true); got != "" {
			t.Errorf("deleted %s preview = %q", kind, got)
		}
	}
}

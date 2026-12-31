package snapshot

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"

	"github.com/google/uuid"
)

type object = map[string]any

var (
	accountID = id(1)
	aliceID   = id(2)
	avatarID  = id(3)
	chatID    = id(4)
	memberID  = id(5)
	messageID = id(6)
)

const (
	created = "2026-03-01T14:52:30Z"
	posted  = "2026-03-02T14:52:30.1234Z"
)

func id(n int) uuid.UUID {
	return uuid.MustParse(fmt.Sprintf("834250ba-0878-4a2f-874b-%012d", n))
}

func profile() object {
	return object{"account_id": aliceID, "username": "alice", "display_name": "Алиса"}
}

func last() object {
	return object{"message_id": messageID, "sender_id": aliceID, "text": "Привет", "created_at": posted, "created_seq": 4}
}

func direct() object {
	return object{
		"chat_id": chatID, "membership_id": memberID, "created_at": created,
		"last_event_seq": 5, "last_read_seq": 1, "unread_count": 2, "last_message": last(),
		"peer": profile(), "title": "Алиса", "description": nil, "members_count": 2,
		"role": "member", "pinned_at": nil, "archived": false, "hidden": false,
		"muted": true, "blocked_by_me": false, "blocked": true, "avatar_id": avatarID,
		"read_receipts": []object{{"after_seq": 0, "through_seq": 2}},
	}
}

func v2() []any {
	entry := []any{chatID, memberID, aliceID, created, 5, 1, nil, nil, 2, "member", nil, false, false, true, false, true,
		[]object{{"after_seq": 0, "through_seq": 2}}, false}
	return []any{entry, profile(), avatarID, 2, last()}
}

func wire(t *testing.T, data any) []byte {
	t.Helper()
	raw, err := json.Marshal(data)
	if err != nil {
		t.Fatal(err)
	}
	return raw
}

func response(t *testing.T, version int, rows ...any) []byte {
	t.Helper()
	if rows == nil {
		rows = []any{}
	}
	obj := object{"account_id": accountID, "own_avatar_id": avatarID, "total": len(rows), "items": rows}
	if version == 1 {
		obj["reuse"] = []any{}
	} else {
		obj["version"] = version
	}
	return wire(t, obj)
}

func mustRead(t *testing.T, req *Request, raw []byte) *Page {
	t.Helper()
	page, err := req.Resolve(raw)
	if err != nil {
		t.Fatalf("reading snapshot: %v, %.1400s", err, raw)
	}
	return page
}

func equalJSON(t *testing.T, data []byte, expected string) {
	t.Helper()
	var a, b any
	if json.Unmarshal(data, &a) != nil || json.Unmarshal([]byte(expected), &b) != nil ||
		string(wire(t, a)) != string(wire(t, b)) {
		t.Fatalf("got %s, expected %s", data, expected)
	}
}

func TestPublicResponseAndWireParity(t *testing.T) {
	preview := json.RawMessage(`{"id":123,"kind":"login","count":1,"unread_count":2,"created_at":"2026-03-01T00:00:00+00:00","secret":"discard"}`)
	if err := ValidatePreview(preview); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		v    int
		data any
	}{{1, direct()}, {2, v2()}} {
		req := Prepare(accountID, nil, tc.v == 2, NewCache())
		body, err := req.Body()
		if err != nil {
			t.Fatal(err)
		}
		previews := ""
		if tc.v == 2 {
			previews = `,"previews":[]`
		}
		equalJSON(t, body, fmt.Sprintf(`{"account_id":"%s","known":{}%s}`, accountID, previews))
		p := mustRead(t, req, response(t, tc.v, tc.data))
		if p.Counts[memberID] != (Count{chatID, 5, 1, 2}) || p.PreviewHits != 0 || p.CountHits != 0 {
			t.Fatal("unexpected counts")
		}
		got, err := p.Render(preview, Capabilities{VoiceMessages: true, SavedMessages: true, Forwarding: true})
		if err != nil {
			t.Fatal(err)
		}
		equalJSON(t, got, fmt.Sprintf(`{
			"items":[{
				"kind":"direct","chat_id":"%[1]s","membership_id":"%[2]s",
				"peer":{"account_id":"%[3]s","username":"alice","display_name":"Алиса"},
				"title":"Алиса","description":null,"members_count":2,"role":"member",
				"pinned_at":null,"archived":false,"hidden":false,"muted":true,
				"blocked":true,"blocked_by_me":false,"avatar_id":"%[4]s",
				"created_at":"2026-03-01T14:52:30Z","last_event_seq":"5","last_read_seq":"1",
				"read_receipts":[{"after_seq":"0","through_seq":"2"}],
				"last_message":{"message_id":"%[5]s","sender_id":"%[3]s","author":null,
					"text":"Привет","created_at":"2026-03-02T14:52:30.123400Z","created_seq":"4","deleted_at":null},
				"unread_count":2
			}],
			"system":{"kind":"system","key":"security","last_event":{
				"id":123,"kind":"login","created_at":"2026-03-01T00:00:00Z","count":1
			},"unread_count":2},
			"own_avatar_id":"%[4]s","capabilities":{"replies":true,"voice_messages":true,"forwarding":true}
		}`, chatID, memberID, aliceID, avatarID, messageID))
	}
}

func TestSecurityPreviewAndEmptyPage(t *testing.T) {
	for _, raw := range []string{"", "{}", `{"id":2,"kind":"future","created_at":"2026-03-01T01:00:00Z","count":0,"unread_count":0}`, `{"id":2,"kind":"login","count":1}`} {
		if ValidatePreview([]byte(raw)) == nil {
			t.Fatalf("accepted %q", raw)
		}
	}
	p := mustRead(t, Prepare(accountID, nil, false, nil), response(t, 1))
	got, err := p.Render([]byte("null"), Capabilities{})
	if err != nil {
		t.Fatal(err)
	}
	equalJSON(t, got, fmt.Sprintf(`{"items":[],"own_avatar_id":"%s","system":null,"capabilities":{"replies":true}}`, avatarID))
}

func TestSavedAndSorting(t *testing.T) {
	saved := v2()
	saved[0] = []any{id(8), id(9), nil, created, 0, 0, nil, nil, 1, "owner", created, false, false, false, false, false, []any{}, true}
	saved[1], saved[2], saved[3], saved[4] = nil, nil, 0, nil
	group := v2()
	group[0] = []any{id(13), id(14), nil, created, 5, 1, "Общая", nil, 2, "admin", nil, true, true, false, true, false, []any{}, false}
	group[1] = nil
	group[4].(object)["author"] = profile()
	old := v2()
	old[0].([]any)[0], old[0].([]any)[1] = id(20), id(21)
	old[4].(object)["created_at"] = created
	cache := NewCache()
	page := mustRead(t, Prepare(accountID, nil, true, cache), response(t, 2, v2(), old, group, saved))
	for i, want := range []uuid.UUID{id(8), id(13), chatID, id(20)} {
		if page.items[i].Chat != want {
			t.Fatalf("item %d: %s", i, page.items[i].Chat)
		}
	}
	for _, tc := range []struct{ include, feature bool }{{false, false}, {false, true}, {true, false}, {true, true}} {
		result, err := page.Render([]byte("null"), Capabilities{IncludeSaved: tc.include, SavedMessages: tc.feature})
		if err != nil {
			t.Fatal(err)
		}
		if strings.Contains(string(result), "Избранное") != tc.include || strings.Contains(string(result), `"saved_messages":true`) != (tc.include && tc.feature) {
			t.Fatalf("unexpected saved filter %s", result)
		}
	}
	// Reuse a cached absence for Saved. The group author must be fresh.
	saved[3], saved[4] = nil, "reuse"
	group[3] = nil
	group[4].(object)["author"].(object)["display_name"] = "Alice"
	p := mustRead(t, Prepare(accountID, page.Counts, true, cache), response(t, 2, group, saved))
	if p.CountHits != 2 || p.PreviewHits != 1 || *p.items[1].Message.Author.Display != "Alice" || len(cache.rows) != 1 {
		t.Fatal("wrong preview reuse")
	}
}

func TestV1CountConfirmation(t *testing.T) {
	row := direct()
	row["unread_count"] = 0
	obj := object{"account_id": accountID, "own_avatar_id": nil, "items": []object{row}, "reuse": []uuid.UUID{memberID}, "total": 1}
	known := Counts{memberID: {chatID, 5, 1, 2}}
	r := Prepare(accountID, known, false, NewCache())
	body, _ := r.Body()
	equalJSON(t, body, fmt.Sprintf(`{"account_id":"%s","known":{"%s":["%s",5,1]}}`, accountID, memberID, chatID))
	p := mustRead(t, r, wire(t, obj))
	if p.CountHits != 1 || p.items[0].Unread != 2 {
		t.Fatal("missed persisted count")
	}
	for field, values := range map[string][]any{
		"account_id": {nil, uuid.New()}, "own_avatar_id": {"invalid"}, "items": {nil, []object{}},
		"reuse": {nil, []any{}, []any{memberID, memberID}, []any{memberID, id(8)}},
		"total": {nil, 2},
	} {
		old := obj[field]
		for _, v := range values {
			obj[field] = v
			if _, err := r.Resolve(wire(t, obj)); err == nil {
				t.Fatalf("accepted %s=%v", field, v)
			}
		}
		obj[field] = old
	}
	for field, values := range map[string][]any{
		"chat_id": {id(99)}, "membership_id": {id(99)}, "last_read_seq": {2}, "last_event_seq": {6},
		"unread_count": {nil, 1}, "role": {"visitor"}, "archived": {nil}, "created_at": {"2026-03-02"},
		"last_message": {nil}, "peer": {object{"account_id": aliceID}},
	} {
		old := row[field]
		for _, v := range values {
			row[field] = v
			if _, err := r.Resolve(wire(t, obj)); err == nil {
				t.Fatalf("accepted row %s=%v", field, v)
			}
		}
		row[field] = old
	}
	delete(row, "description")
	if _, err := r.Resolve(wire(t, obj)); err == nil {
		t.Fatal("accepted incomplete card")
	}
}

func TestV2RejectsMalformedSnapshotBeforeCaching(t *testing.T) {
	cache := NewCache()
	req := Prepare(accountID, nil, true, cache)
	reject := func(raw []byte) {
		t.Helper()
		if _, err := req.Resolve(raw); err == nil {
			t.Fatalf("accepted %s", raw)
		}
		if len(cache.rows) != 0 {
			t.Fatal("partial snapshot warmed cache")
		}
	}
	reject(response(t, 3, v2()))
	reject(response(t, 2, v2()[:4]))
	reject(response(t, 2, append(v2(), nil)))
	for i, values := range map[int][]any{
		0: {nil, v2()[0].([]any)[:17], append(v2()[0].([]any), 0)}, 1: {nil, false},
		2: {1}, 3: {nil, -1, 5, "2"}, 4: {nil, "reuse", "unexpected"},
	} {
		for _, val := range values {
			r := v2()
			r[i] = val
			reject(response(t, 2, r))
		}
	}
	for i, values := range map[int][]any{
		0: {nil}, 1: {nil}, 2: {nil, accountID}, 3: {nil, "2026-03-01T14:52:30"},
		4: {nil, 2}, 5: {nil, -1, 6}, 8: {nil}, 9: {"guest"}, 10: {"bad"},
		11: {nil}, 12: {nil}, 13: {nil}, 14: {nil}, 15: {nil},
		16: {nil, []object{{"through_seq": 1}}, []object{{"after_seq": 2, "through_seq": 2}},
			[]object{{"after_seq": 1, "through_seq": 6}}},
		17: {nil, true},
	} {
		for _, val := range values {
			r := v2()
			r[0].([]any)[i] = val
			reject(response(t, 2, r))
		}
	}
	for key, val := range map[string]any{
		"author": profile(), "sender_id": id(8), "created_seq": 6, "deleted_at": posted,
		"text": nil, "message_id": nil, "created_at": nil,
	} {
		r := v2()
		r[4].(object)[key] = val
		reject(response(t, 2, r))
	}
	second := v2()
	second[0].([]any)[0] = id(44)
	reject(response(t, 2, v2(), second))
	second[0].([]any)[0], second[0].([]any)[1] = chatID, id(45)
	reject(response(t, 2, v2(), second))
	second[0].([]any)[0], second[3] = id(44), -1
	reject(response(t, 2, v2(), second))
}

func TestV2RequiresExactCountConfirmation(t *testing.T) {
	r := v2()
	r[3] = nil
	for _, known := range []Count{
		{id(33), 5, 1, 2}, {chatID, 4, 1, 2}, {chatID, 5, 2, 2}, {chatID, 5, 1, -1}, {chatID, 5, 1, 5},
	} {
		req := Prepare(accountID, Counts{memberID: known}, true, NewCache())
		if _, err := req.Resolve(response(t, 2, r)); err == nil {
			t.Fatalf("accepted bad version or unread value %v", known)
		}
	}
	req := Prepare(accountID, Counts{memberID: {chatID, 5, 1, 2}}, true, nil)
	if _, err := req.Resolve(response(t, 2, v2())); err == nil {
		t.Fatal("matching version requires null count")
	}
}

func TestLargeSnapshotPreservesSequencePrecision(t *testing.T) {
	const seq int64 = 9007199254740993
	rows := make([]any, 501)
	for i := range rows {
		item := v2()
		entry := item[0].([]any)
		entry[0], entry[1], entry[4] = id(1000+i), id(2000+i), seq
		item[4].(object)["created_seq"] = seq
		rows[i] = item
	}
	p := mustRead(t, Prepare(accountID, nil, true, nil), response(t, 2, rows...))
	got, err := p.Render([]byte("null"), Capabilities{IncludeSaved: true})
	if err != nil {
		t.Fatal(err)
	}
	if p.items[0].Chat != id(1500) || len(p.Counts) != len(rows) ||
		strings.Count(string(got), `"created_seq":"9007199254740993"`) != len(rows) {
		t.Fatal("snapshot was truncated or lost precision")
	}
}

package server

import (
	"context"
	"encoding/json"
	"errors"
	"maps"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"

	"github.com/google/uuid"

	"simplechat/chat-read/probe"
	"simplechat/inbox/internal/rpc"
	"simplechat/inbox/internal/snapshot"
)

const (
	account  = "00000000-0000-4000-8000-000000000001"
	chat     = "00000000-0000-4000-8000-000000000002"
	member   = "00000000-0000-4000-8000-000000000003"
	emptyV1  = `{"account_id":"` + account + `","own_avatar_id":null,"total":0,"items":[],"reuse":[]}`
	v2Prefix = `{"version":2,"account_id":"` + account + `","own_avatar_id":null,`
	emptyV2  = v2Prefix + `"total":0,"items":[]}`
	saved    = `[["` + chat + `","` + member + `",null,"2026-01-01T00:00:00Z",0,0,null,null,1,"owner",null,false,false,false,false,false,[],true],null,null,0,null]`
	savedV2  = v2Prefix + `"total":1,"items":[` + saved + `]}`
	badTail  = v2Prefix + `"total":2,"items":[` + saved + `,` + saved + `]}`
)

type lookup struct {
	Account  string                     `json:"account_id"`
	Known    map[string]json.RawMessage `json:"known"`
	Previews []string                   `json:"previews"`
}

type fakeUpstream struct {
	t            *testing.T
	resolves     int
	deny, failed *rpc.Error
	system       string
	answers      []string
	calls        []lookup
}

func (f *fakeUpstream) WithContext(r *http.Request) *http.Request { return r }
func (f *fakeUpstream) Close()                                    {}
func (f *fakeUpstream) Resolve(*http.Request) (uuid.UUID, json.RawMessage, *rpc.Error) {
	f.resolves++
	return uuid.MustParse(account), json.RawMessage(f.system), f.deny
}
func (f *fakeUpstream) Snapshot(_ context.Context, data []byte, v2 bool) ([]byte, *rpc.Error) {
	f.t.Helper()
	var call lookup
	if json.Unmarshal(data, &call) != nil || call.Account != account || call.Known == nil || (call.Previews != nil) != v2 {
		f.t.Fatalf("invalid snapshot request %s (v2=%t)", data, v2)
	}
	f.calls = append(f.calls, call)
	if f.failed != nil {
		return nil, f.failed
	}
	if len(f.answers) == 0 {
		f.t.Fatal("unexpected snapshot attempt")
	}
	answer := f.answers[0]
	f.answers = f.answers[1:]
	return []byte(answer), nil
}

type fakeCounts struct {
	t                 *testing.T
	reads, writes     int
	known, updated    snapshot.Counts
	readErr, writeErr error
}

func (c *fakeCounts) Read(ctx context.Context, id uuid.UUID) (snapshot.Counts, error) {
	c.t.Helper()
	if _, ok := ctx.Deadline(); !ok || id.String() != account {
		c.t.Fatal("unbounded read or wrong account")
	}
	c.reads++
	return c.known, c.readErr
}
func (c *fakeCounts) Update(ctx context.Context, id uuid.UUID, old, next snapshot.Counts) error {
	c.t.Helper()
	if _, ok := ctx.Deadline(); !ok || id.String() != account || !maps.Equal(c.known, old) {
		c.t.Fatal("unbounded update or wrong cache revision")
	}
	c.writes++
	c.updated = maps.Clone(next)
	return c.writeErr
}
func (c *fakeCounts) Prune(context.Context) error { return nil }
func (c *fakeCounts) Close()                      {}

func fixture(t *testing.T, answers ...string) (*Server, *fakeUpstream, *fakeCounts) {
	t.Helper()
	f := &fakeUpstream{t: t, answers: answers, system: "null"}
	c := &fakeCounts{t: t}
	return &Server{client: f, counts: c, v2: true, previews: snapshot.NewCache()}, f, c
}

func get(t *testing.T, s *Server, path string, status int) string {
	t.Helper()
	w := httptest.NewRecorder()
	s.Handler().ServeHTTP(w, httptest.NewRequest(http.MethodGet, path, nil))
	if w.Code != status || w.Header().Get("Cache-Control") != "no-store" || w.Header().Get("X-Content-Type-Options") != "nosniff" {
		t.Fatalf("%s: %d %v %s", path, w.Code, w.Header(), w.Body)
	}
	if status == 200 && strings.HasPrefix(path, "/v1/chats") && w.Header().Get("Content-Length") != strconv.Itoa(w.Body.Len()) {
		t.Error("missing or incorrect content length")
	}
	return w.Body.String()
}

func TestRejectUnknownSnapshotModeAtStartup(t *testing.T) {
	t.Setenv("SIMPLECHAT_SERVICE", "inbox")
	t.Setenv("SIMPLECHAT_INBOX_SNAPSHOT", "typo")
	if _, err := New(t.Context(), nil); err == nil || err.Error() != "invalid Inbox snapshot mode" {
		t.Fatalf("expected snapshot configuration error, got %v", err)
	}
}

func TestHealthDoesNotReadDependencies(t *testing.T) {
	s, f, c := fixture(t)
	if got := get(t, s, "/health", 200); got != `{"service":"inbox"}` {
		t.Fatal(got)
	}
	get(t, s, "/internal/diagnostics", 404)
	w := httptest.NewRecorder()
	s.Handler().ServeHTTP(w, httptest.NewRequest(http.MethodHead, "/v1/chats", nil))
	if w.Code != 405 || f.resolves != 0 || c.reads != 0 {
		t.Fatal("unexpected list access")
	}
}

func TestOptInDiagnosticsRecordOnlyMeasurements(t *testing.T) {
	t.Setenv("SIMPLECHAT_INBOX_DIAGNOSTICS", "1")
	s, _, _ := fixture(t, badTail, emptyV1)
	s.diagnostics = probe.New()
	const traceID = "11223344556677889900aabbccddeeff"
	r := httptest.NewRequest(http.MethodGet, "/v1/chats?private=hidden-value", nil)
	r.Header.Set("X-Load-Trace", traceID)
	s.Handler().ServeHTTP(httptest.NewRecorder(), r)
	body := get(t, s, "/internal/diagnostics", 200)
	var records map[string]map[string]int64
	if json.Unmarshal([]byte(body), &records) != nil || len(records) != 1 ||
		records[traceID]["status"] != 200 || records[traceID]["invalid_snapshot"] != 1 ||
		records[traceID]["list_response_bytes"] == 0 ||
		records[traceID]["response_bytes"] == 0 || strings.Contains(body, account) ||
		strings.Contains(body, chat) || strings.Contains(body, "hidden-value") {
		t.Fatal("invalid diagnostic record")
	}
}

func TestRejectBeforeCache(t *testing.T) {
	s, f, c := fixture(t)
	f.deny = &rpc.Error{Status: 401, Code: "invalid_session"}
	if got := get(t, s, "/v1/chats", 401); got != `{"code":"invalid_session"}` {
		t.Fatal(got)
	}
	f.deny = nil
	f.system = `{"kind":"login"}`
	if got := get(t, s, "/v1/chats", 503); got != `{"code":"service_unavailable"}` {
		t.Fatal(got)
	}
	if f.resolves != 2 || c.reads != 0 || c.writes != 0 {
		t.Fatal("unverified account reached the cache")
	}
}

func TestInvalidSnapshotFallback(t *testing.T) {
	for _, tc := range []struct {
		name, second string
		status       int
	}{
		{"recovered", emptyV1, 200},
		{"also invalid", `{}`, 503},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s, f, c := fixture(t, badTail, tc.second)
			c.known = snapshot.Counts{uuid.MustParse(account): {ChatID: uuid.MustParse(chat), Event: 7, Read: 3, Unread: 1}}
			body := get(t, s, "/v1/chats?include_saved=1", tc.status)
			if f.resolves != 1 || c.reads != 1 || len(f.calls) != 2 || len(f.calls[0].Known) != 1 || f.calls[0].Previews == nil ||
				len(f.calls[1].Known) != 0 || f.calls[1].Previews != nil {
				t.Fatal("expected one resolution, then v2 with hints and one full v1 request")
			}
			if strings.Contains(body, chat) || len(c.updated) != 0 || (tc.status == 503 && c.writes != 0) || (tc.status == 200 && c.writes != 1) {
				t.Fatal("partial list exposed or cached")
			}
			// The valid first row must not leave a preview in the process cache.
			hint := snapshot.Counts{uuid.MustParse(member): {ChatID: uuid.MustParse(chat)}}
			data, err := snapshot.Prepare(uuid.MustParse(account), hint, true, s.previews).Body()
			if err != nil || !strings.Contains(string(data), `"previews":[]`) {
				t.Fatal("invalid snapshot populated previews")
			}
		})
	}
}

func TestChatUnavailableDoesNotReplayOrPublish(t *testing.T) {
	s, f, c := fixture(t)
	f.failed = rpc.Unavailable(context.Background())
	c.known = snapshot.Counts{uuid.MustParse(member): {ChatID: uuid.MustParse(chat)}}
	if got := get(t, s, "/v1/chats", 503); got != `{"code":"service_unavailable"}` || len(f.calls) != 1 || f.resolves != 1 || c.writes != 0 {
		t.Fatal("transport failure was treated as a snapshot validation failure")
	}
}

func TestCacheOffline(t *testing.T) {
	s, f, c := fixture(t, savedV2, emptyV2)
	if got := get(t, s, "/v1/chats?include_saved=1", 200); !strings.Contains(got, chat) || len(c.updated) != 1 {
		t.Fatal("failed to warm caches")
	}
	// Simulate a failing cursor returning a partial result. Chat now confirms no memberships.
	c.known, c.readErr = c.updated, errors.New("cache unavailable")
	body := get(t, s, "/v1/chats?include_saved=1", 200)
	if strings.Contains(body, chat) || !strings.Contains(body, `"items":[]`) || c.writes != 1 || len(f.calls) != 2 ||
		len(f.calls[1].Known) != 0 || len(f.calls[1].Previews) != 0 {
		t.Fatal("failed cache read affected the next list")
	}
}

func TestCapabilitiesAndCacheWriteFailure(t *testing.T) {
	s, f, c := fixture(t, savedV2, savedV2, savedV2, savedV2, savedV2, savedV2)
	c.writeErr = errors.New("offline")
	f.system = `{"kind":"login","id":9,"created_at":"2026-01-01T00:00:00Z","count":1,"unread_count":1,"private":"hidden-value"}`
	enabled := snapshot.Capabilities{SavedMessages: true, Forwarding: true, VoiceMessages: true}
	for _, tc := range []struct {
		caps  snapshot.Capabilities
		query string
		flags map[string]bool
		items int
	}{
		{enabled, "?include_saved=1", map[string]bool{"saved_messages": true, "replies": true, "forwarding": true, "voice_messages": true}, 1},
		{enabled, "", map[string]bool{"replies": true, "forwarding": true, "voice_messages": true}, 0},
		{snapshot.Capabilities{}, "?include_saved=yes", map[string]bool{"replies": true}, 1},
		{snapshot.Capabilities{VoiceTranscription: true}, "?include_saved=yes", map[string]bool{"replies": true, "voice_transcription": true}, 1},
		{snapshot.Capabilities{LocalVoiceTranscription: true}, "", map[string]bool{"replies": true, "local_voice_transcription": true}, 0},
		{snapshot.Capabilities{VoiceTranscription: true, LocalVoiceTranscription: true}, "",
			map[string]bool{"replies": true, "voice_transcription": true, "local_voice_transcription": true}, 0},
	} {
		s.caps = tc.caps
		body := get(t, s, "/v1/chats"+tc.query, 200)
		var data struct {
			Capabilities map[string]bool   `json:"capabilities"`
			Items        []json.RawMessage `json:"items"`
		}
		if json.Unmarshal([]byte(body), &data) != nil || len(data.Items) != tc.items || !maps.Equal(data.Capabilities, tc.flags) ||
			strings.Contains(body, "hidden-value") || !strings.Contains(body, `"key":"security"`) {
			t.Fatalf("unexpected public list %s", body)
		}
	}
	if c.writes != 6 || f.resolves != 6 {
		t.Error("wrong number of attempts")
	}
}

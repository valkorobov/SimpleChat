package server

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"simplechat/chat-read/probe"
	"simplechat/chat-read/shared"
	"simplechat/chat-write/internal/write"
)

const id = "11111111-2222-3333-4444-555555555555"

func request(method, body string) *http.Request {
	r := httptest.NewRequest(method, "/v1/", strings.NewReader(body))
	r.Header.Set("X-Membership-Id", id)
	r.SetPathValue("chat_id", id)
	r.SetPathValue("message_id", id)
	return r
}

func parse(r *http.Request, op, actor string) (write.Command, error) {
	body, err := readFields(r, op)
	if err != nil {
		return write.Command{}, err
	}
	return body.command(r, op, actor)
}

func TestSendContract(t *testing.T) {
	for _, tc := range []struct {
		kind, fields string
		valid        bool
	}{
		{"text", `"text":"🌞\r\n@user","mentions":[{"account_id":"` + id + `","start":2,"end":7}]`, true},
		{"text", `"text":"` + strings.Repeat("x", 4095) + `\r\n"`, true},
		{"text", `"text":"` + strings.Repeat("x", 4097) + `"`, false},
		{"text", `"text":null`, false}, {"text", `"text":"hi","mentions":null`, false},
		{"text", `"text":"hi","mentions":[{"account_id":"` + id + `","end":5}]`, false},
		{"text", `"Text":"x"`, false}, {"text", `"text":"x","reply_to_message_id":null`, true},
		{"text", `"text":"x","reply_to_message_id":""`, false},
		{"photo", `"asset_id":"` + id + `","caption":null`, true},
		{"video", `"asset_id":"` + id + `"`, true},
		{"file", `"asset_id":"` + id + `","caption":"описание"`, true},
		{"voice", `"asset_id":"` + id + `","caption":""`, false},
		{"voice", `"asset_id":"` + id + `"`, true},
		{"sticker", `"sticker_id":"sun"`, true}, {"sticker", `"sticker_id":"SUN"`, false},
		{"forward", `"source_chat_id":"` + id + `","source_membership_id":"` + id + `","source_message_id":"` + id + `","source_content_version":2`, true},
		{"forward", `"source_chat_id":"` + id + `","source_membership_id":"` + id + `","source_message_id":"` + id + `","source_content_version":2.0`, false},
		{"forward", `"source_chat_id":"` + id + `"`, false},
	} {
		t.Run(tc.kind, func(t *testing.T) {
			body := `{"kind":"` + tc.kind + `","client_message_id":"` + id + `",` + tc.fields + `}`
			cmd, err := parse(request("POST", body), "send", id)
			if (err == nil) != tc.valid || tc.valid && (cmd.Kind != tc.kind || cmd.ClientID != id || cmd.Actor != id || cmd.ChatID != id || cmd.MembershipID != id) {
				t.Fatalf("invalid contract result: %v", err)
			}
		})
	}
}

func TestMentionOffsetCoercion(t *testing.T) {
	for _, tc := range []struct {
		start, end string
		valid      bool
	}{
		{`0`, `5`, true}, {`"0"`, `"5"`, true}, {`false`, `5.0`, true},
		{`0.0`, `5e0`, true}, {`" 00 "`, `"+0_5.00"`, true},
		{`null`, `5`, false}, {`0`, `null`, false}, {`0.1`, `5`, false},
		{`"0"`, `"5.1"`, false}, {`0`, `"5e0"`, false}, {`[]`, `5`, false},
	} {
		body := `{"kind":"text","client_message_id":"` + id + `","text":"@user","mentions":[{"account_id":"` + id + `","start":` + tc.start + `,"end":` + tc.end + `}]}`
		cmd, err := parse(request("POST", body), "send", id)
		if (err == nil) != tc.valid || tc.valid && (len(cmd.Mentions) != 1 || cmd.Mentions[0].Start != 0 || cmd.Mentions[0].End != 5) {
			t.Errorf("offsets %s, %s: %v, %v", tc.start, tc.end, cmd.Mentions, err)
		}
	}
}

func TestMessageUnicode(t *testing.T) {
	for _, tc := range []struct {
		raw, want string
	}{
		{`\ud83d\uDE00`, "😀"}, {`\\uD800`, `\uD800`}, {`\\\ud83d\ude00`, `\😀`},
		{`�`, "�"}, {`\ufffd`, "�"}, {`\uFFFD\\udfff`, `�\udfff`},
		{`\ud800`, ""}, {`\udfff`, ""}, {`\ud800\u0061`, ""}, {`\ud800\ud800`, ""},
		{`\\\uD800`, ""}, {`\uD800\\uDC00`, ""}, {"\xff", ""},
	} {
		for _, req := range []struct {
			op, method, prefix string
		}{
			{"send", "POST", `{"kind":"text","client_message_id":"` + id + `","text":"`},
			{"send", "POST", `{"kind":"file","client_message_id":"` + id + `","asset_id":"` + id + `","caption":"`},
			{"edit", "PATCH", `{"expected_version":1,"text":"`},
			{"edit", "PATCH", `{"expected_version":1,"caption":"`},
		} {
			cmd, err := parse(request(req.method, req.prefix+tc.raw+`"}`), req.op, id)
			if (err == nil) != (tc.want != "") || cmd.Text != tc.want {
				t.Errorf("%s%q: got %q, %v", req.prefix, tc.raw, cmd.Text, err)
			}
		}
	}
}

func TestBodyBeforeAdmissionAndAuthentication(t *testing.T) {
	const limit = 1 << 20
	for _, tc := range []struct {
		op, body string
		status   int
	}{
		{"send", `{"broken":`, 422}, {"edit", `{}{}`, 422}, {"send", `[`, 422},
		{"send", "{}" + strings.Repeat(" ", limit-1), 422},
		{"send", "{}" + strings.Repeat(" ", limit-2), 401},
		{"send", `{}`, 401}, {"edit", `[]`, 401}, {"send", "", 401},
		{"delete", `{`, 401}, {"react", `{`, 401}, {"unreact", `{`, 401},
	} {
		s := &Server{admission: newAdmission(1)}
		r := request("POST", tc.body)
		r.Header.Set("X-SimpleChat-Client", "ios")
		rec := httptest.NewRecorder()
		s.mutation(tc.op)(rec, r)
		count := s.admission.admitted.Load() + s.admission.actions.Load()
		if rec.Code != tc.status || (count == 0) != (tc.status == 422) {
			t.Errorf("%s %d bytes: got %d, admitted %d", tc.op, len(tc.body), rec.Code, count)
		}
		left, err := io.ReadAll(r.Body)
		if err != nil || (len(left) == 0) != (tc.op == "send" || tc.op == "edit") {
			t.Errorf("%s: unexpected remaining body size %d, %v", tc.op, len(left), err)
		}
	}
}

func TestEditContract(t *testing.T) {
	for _, body := range []string{`{"expected_version":1,"caption":null}`, `{"expected_version":2,"text":"edited"}`} {
		cmd, err := parse(request("PATCH", body), "edit", id)
		if err != nil || cmd.IsCaption != strings.Contains(body, "caption") || cmd.MessageID != id {
			t.Fatal(err)
		}
	}
	for _, body := range []string{`{"expected_version":1,"caption":null,"text":"bad"}`, `{"expected_version":0,"text":"x"}`, `{"expected_version":"2","text":"edited"}`, `{"expected_version":null}`} {
		if _, err := parse(request("PATCH", body), "edit", id); err == nil {
			t.Fatal("invalid edit accepted")
		}
	}
}

func TestBrowserMutationsNeedCSRFAndOrigin(t *testing.T) {
	for _, method := range []string{"POST", "PATCH", "PUT", "DELETE"} {
		for _, code := range []string{"invalid_origin", "invalid_csrf"} {
			r := request(method, "")
			r.Header.Set("X-SimpleChat-Client", "web")
			if code == "invalid_csrf" {
				r.Header.Set("Origin", "https://chat.test")
			}
			var resolver *shared.Resolver
			_, err := resolver.Authenticate(r, "https://chat.test")
			var e *shared.Error
			if !errors.As(err, &e) || e.Status != 403 || e.Code != code {
				t.Fatalf("%s: %v", method, err)
			}
		}
	}
}

func TestAdmission(t *testing.T) {
	a := newAdmission(1)
	ctx, cancel := context.WithCancel(t.Context())
	if !a.enter(ctx, nil) {
		t.Fatal("initial slot")
	}
	cancel()
	t.Setenv("SIMPLECHAT_STORAGE_DIAGNOSTICS", "1")
	ctx, timings := write.WithTimings(ctx)
	if a.enter(ctx, timings) {
		t.Fatal("admitted a cancelled waiter")
	}
	if timings["admission_start_us"] <= 0 || timings["admitted_us"] != 0 || timings["released_us"] != 0 {
		t.Fatal("marked a cancelled waiter as occupying a slot", timings)
	}
	a.waiting.Store(128)
	if a.enter(t.Context(), nil) {
		t.Fatal("queue full")
	}
	a.waiting.Store(0)
	a.leave(nil)
	if !a.enter(t.Context(), nil) {
		t.Fatal("slot leak")
	}
	a.leave(nil)
	if a.admitted.Load() != 2 || a.rejected.Load() != 2 || a.waited.Load() != 1 {
		t.Fatal(a.counters(map[string]int64{}))
	}
	off := newAdmission(0)
	for range 130 {
		if !off.enter(t.Context(), nil) {
			t.Fatal("limiter enabled")
		}
	}
}

func TestHTTPFailurePrivacy(t *testing.T) {
	r := httptest.NewRecorder()
	respond(r, 0, nil, errors.New("private SQL error"))
	var answer map[string]string
	if r.Code != 503 || json.Unmarshal(r.Body.Bytes(), &answer) != nil || len(answer) != 1 || answer["code"] != "service_unavailable" {
		t.Fatal("unexpected response")
	}
}

func TestIncompleteProfilesNeverReachPostgres(t *testing.T) {
	key := strings.Repeat("a", 32)
	service := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/internal/profiles/snapshot" || r.Header.Get("X-Internal-Token") != key {
			t.Error("wrong credentials or path")
		}
		w.Write([]byte("[]"))
	}))
	defer service.Close()
	resolver, err := shared.NewResolver(service.URL, strings.Repeat("b", 32), nil)
	if err != nil {
		t.Fatal(err)
	}
	defer resolver.Close()
	s := &Server{identity: resolver, profileKey: key}
	if err = s.refresh(t.Context(), []string{id}); !errors.Is(err, unavailable) {
		t.Errorf("incomplete snapshot: %v", err)
	}
}

func TestSendFailsClosedOnAmbiguousCredentialsAndIdentityOutage(t *testing.T) {
	identity := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusServiceUnavailable)
	}))
	defer identity.Close()
	resolver, err := shared.NewResolver(identity.URL, strings.Repeat("a", 32), nil)
	if err != nil {
		t.Fatal(err)
	}
	defer resolver.Close()
	s := &Server{identity: resolver, admission: newAdmission(1)}
	handler := s.Handler()
	for _, duplicate := range []string{"Authorization", "X-Session-Id", ""} {
		req := httptest.NewRequest("POST", "/v1/chats/"+id+"/messages", strings.NewReader(`{"kind":"text","client_message_id":"`+id+`","text":"test"}`))
		req.Header.Set("X-Membership-Id", id)
		req.Header.Set("X-SimpleChat-Client", "ios")
		req.Header.Set("X-Session-Id", id)
		req.Header.Set("Authorization", "Bearer test")
		status, code := 503, "service_unavailable"
		if duplicate != "" {
			req.Header.Add(duplicate, req.Header.Get(duplicate))
			status, code = 401, "invalid_session"
		}
		rec := httptest.NewRecorder()
		handler.ServeHTTP(rec, req)
		if rec.Code != status || rec.Body.String() != `{"code":"`+code+`"}` ||
			rec.Header().Get("Cache-Control") != "no-store" || rec.Header().Get("X-Content-Type-Options") != "nosniff" {
			t.Errorf("duplicate %q: %d %s", duplicate, rec.Code, rec.Body.String())
		}
	}
}

func TestDiagnosticSend(t *testing.T) {
	const trace = "00112233445566778899aabbccddeeff"
	for _, cfg := range []struct{ mode, storage string }{{"0", "0"}, {"0", "1"}, {"1", "0"}, {"1", "1"}} {
		t.Run(cfg.mode+"-"+cfg.storage, func(t *testing.T) {
			mode := cfg.mode
			t.Setenv("SIMPLECHAT_INBOX_DIAGNOSTICS", mode)
			t.Setenv("SIMPLECHAT_STORAGE_DIAGNOSTICS", cfg.storage)
			expected := ""
			if mode == "1" {
				expected = trace
			}
			service := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/internal/resolve" || r.Header.Get("X-Load-Trace") != expected {
					t.Error("unexpected Identity trace")
				}
				w.WriteHeader(401)
				w.Write([]byte(`{"code":"invalid_session"}`))
			}))
			defer service.Close()
			resolver, err := shared.NewResolver(service.URL, strings.Repeat("a", 32), nil)
			if err != nil {
				t.Fatal(err)
			}
			defer resolver.Close()
			s := &Server{identity: resolver, admission: newAdmission(1), diagnostics: probe.New()}
			handler := s.Handler()
			r := httptest.NewRequest("POST", "/v1/chats/"+id+"/messages", strings.NewReader(`{"text":"private body"}`))
			r.Header.Set("X-Load-Trace", trace)
			r.Header.Set("X-Session-Id", id)
			r.Header.Set("X-SimpleChat-Client", "ios")
			r.Header.Set("Authorization", "Bearer private-token")
			rec := httptest.NewRecorder()
			handler.ServeHTTP(rec, r)
			if rec.Code != 401 || rec.Body.String() != `{"code":"invalid_session"}` || rec.Header().Get("X-Load-Trace") != "" {
				t.Fatal("diagnostics changed the public response")
			}
			rec = httptest.NewRecorder()
			handler.ServeHTTP(rec, httptest.NewRequest("GET", "/internal/diagnostics", nil))
			if mode == "0" {
				if rec.Code != 404 {
					t.Fatal("diagnostic endpoint enabled by default")
				}
				return
			}
			var data map[string]map[string]int64
			if json.Unmarshal(rec.Body.Bytes(), &data) != nil || len(data) != 1 || strings.Contains(rec.Body.String(), "private") {
				t.Fatal("unexpected diagnostic payload")
			}
			row := data[trace]
			if row["identity"] <= 0 || row["total"] < row["identity"] || row["execute"] != 0 {
				t.Fatal(row)
			}
			for _, name := range []string{"admission_start_us", "admitted_us", "released_us", "commit_count"} {
				if _, exists := row[name]; exists != (cfg.storage == "1") {
					t.Fatal("unexpected storage diagnostics", row)
				}
			}
			if cfg.storage == "1" && (row["admission_start_us"] <= 0 ||
				row["admitted_us"] < row["admission_start_us"] || row["released_us"] < row["admitted_us"] ||
				row["commit_count"] != 0) {
				t.Fatal("incorrect admission interval", row)
			}
		})
	}
}

package registration

import (
	"bytes"
	"crypto/aes"
	"crypto/cipher"
	"crypto/ecdh"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/google/uuid"

	"simplechat/notifications/internal/core"
)

const (
	origin     = "https://chat.test"
	internal   = "test-identity-private-token-1234567890"
	voipKey    = "test-pushkit-private-token-1234567890"
	token      = "0123456789abcdef0123456789abcdef"
	secret     = token + token
	devicePath = "/v1/notifications/device"
	voipPath   = "/v1/notifications/voip-device"
	webPath    = "/v1/notifications/web"
)

// Use the actual HTTP bridge with an in-process Identity. A browser cannot
// claim an iOS device and even a legacy client cannot request activity.
type fixture struct {
	s       *core.Service
	handler http.Handler
	revoked atomic.Bool
}

func setup(t *testing.T) *fixture {
	t.Helper()
	f := new(fixture)
	identity := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Internal-Token") != internal || r.Method != "POST" {
			t.Error("wrong credentials or method")
		}
		var body struct {
			Client     string    `json:"client"`
			ID         uuid.UUID `json:"expected_id"`
			Activity   bool      `json:"activity"`
			Generation *int      `json:"generation"`
		}
		if json.NewDecoder(r.Body).Decode(&body) != nil || body.Activity {
			t.Error("invalid or active session check")
		}
		switch r.URL.Path {
		case "/internal/resolve":
			now := time.Now().UTC()
			core.Write(w, 200, map[string]any{
				"session_id": body.ID, "account_id": body.ID, "client": body.Client, "generation": 7,
				"last_user_activity_at": now, "created_at": now, "access_expires_at": now.Add(time.Hour), "revoked_at": nil,
			})
		case "/internal/push/session":
			if body.Generation != nil && *body.Generation != 7 {
				t.Error("wrong generation")
			}
			core.Write(w, 200, !f.revoked.Load())
		default:
			t.Error("unexpected route")
			w.WriteHeader(404)
		}
	}))
	t.Cleanup(identity.Close)
	for k, v := range map[string]string{
		"INTERNAL_TOKEN": internal, "VOIP_RPC_KEY": voipKey, "WEB_CALL_RPC_KEY": "test-call-private-token-1234567890",
		"SESSION_OWNER": "identity", "WEB_ORIGIN": origin,
		"IDENTITY_URL": identity.URL, "CALLS_URL": identity.URL, "CHAT_URL": identity.URL, "SESSION_URL": identity.URL,
	} {
		t.Setenv("SIMPLECHAT_"+k, v)
	}
	client, err := core.NewClient()
	if err != nil {
		t.Fatal(err)
	}
	block, err := aes.NewCipher(make([]byte, 32))
	if err != nil {
		t.Fatal(err)
	}
	key, err := cipher.NewGCM(block)
	if err != nil {
		t.Fatal(err)
	}
	f.s = &core.Service{RPC: client, Key: key}
	t.Cleanup(f.s.Close)
	mux := http.NewServeMux()
	Register(mux, f.s)
	f.handler = f.s.Handler(mux)
	return f
}

func req(method, path, client string, sid uuid.UUID, body, revision string) *http.Request {
	r := httptest.NewRequest(method, path, strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("X-SimpleChat-Client", client)
	r.Header.Set("X-Session-Id", sid.String())
	r.Header.Set("X-User-Activity", "1")
	if client == "web" {
		r.Header.Set("Origin", origin)
		r.Header.Set("X-CSRF-Protection", "1")
		r.Header.Set("Cookie", "__Host-sc-access=private")
	} else {
		r.Header.Set("Authorization", "Bearer private")
	}
	if revision != "" {
		r.Header.Set("X-Binding-Revision", revision)
	}
	return r
}

func (f *fixture) check(t *testing.T, r *http.Request, want int) []byte {
	t.Helper()
	w := httptest.NewRecorder()
	f.handler.ServeHTTP(w, r)
	if w.Code != want || w.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("%s %s: got %d, want %d", r.Method, r.URL.Path, w.Code, want)
	}
	if want == 204 && w.Body.Len() != 0 {
		t.Fatal("unexpected response body")
	}
	if bytes.Contains(w.Body.Bytes(), []byte(token)) || bytes.Contains(w.Body.Bytes(), []byte("googleapis.com")) {
		t.Fatal("registration details exposed")
	}
	return w.Body.Bytes()
}

func publicKey(t *testing.T) []byte {
	t.Helper()
	priv, err := ecdh.P256().GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	return priv.PublicKey().Bytes()
}

func webBody(t *testing.T) string {
	return `{"mode":"hidden","key_id":"current","subscription":{"endpoint":"https://fcm.googleapis.com/private","keys":{"auth":"AAAAAAAAAAAAAAAAAAAAAA","p256dh":"` +
		base64.RawURLEncoding.EncodeToString(publicKey(t)) + `"}}}`
}

func TestWebValidation(t *testing.T) {
	f := setup(t)
	id := uuid.New()
	body := webBody(t)
	put := func(body string) *http.Request { return req("PUT", webPath, "web", id, body, "initial") }
	if got := f.check(t, put(body), 503); string(got) != `{"code":"push_unavailable"}` {
		t.Fatal("disabled registration")
	}
	f.check(t, req("GET", webPath, "ios", id, "", ""), 403)
	f.check(t, req("PUT", webPath, "ios", id, body, "initial"), 403)
	f.check(t, req("DELETE", webPath, "web", id, "", ""), 422)
	csrf := put(body)
	csrf.Header.Del("X-CSRF-Protection")
	f.check(t, csrf, 403)
	duplicate := put(body)
	duplicate.Header.Add("X-Binding-Revision", "initial")
	f.check(t, duplicate, 422)
	for _, selection := range []string{
		"null", `{"incoming_call":true}`, `{"incoming_call":true,"membership":null,"message":true,"security":true}`,
		`{"incoming_call":1,"membership":false,"message":true,"security":true}`,
		`{"incoming_call":false,"membership":false,"message":false,"security":false}`,
		`{"incoming_call":true,"membership":false,"message":true,"security":true,"extra":false}`,
	} {
		f.check(t, put(body[:len(body)-1]+`,"events":`+selection+"}"), 422)
	}
	for _, bad := range []string{
		strings.Replace(body, "fcm.googleapis.com", "localhost", 1),
		strings.Replace(body, "current", "bad.key", 1),
		strings.Replace(body, "hidden", "other", 1),
		strings.Replace(body, "mode", "Mode", 1),
		strings.Replace(body, "mode", "session_id", 1),
		strings.Replace(body, "AAAAAAAAAAAAAAAAAAAAAA", "not a key", 1),
	} {
		f.check(t, put(bad), 422)
	}
}

func TestNativeValidation(t *testing.T) {
	f := setup(t)
	id := uuid.New()
	device := func(value string) *http.Request {
		return req("PUT", devicePath, "ios", id, `{"token":"`+token+`","preview":`+value+"}", "")
	}
	for _, bad := range []string{
		`{}`, `{"version":true,"mode":"hidden"}`, `{"version":1,"mode":"full"}`, `{"version":1,"mode":"hidden","public_key":null}`,
		`{"version":1,"mode":"hidden","public_key":"bad"}`, `{"version":1,"mode":"full","public_key":"` + base64.StdEncoding.EncodeToString(append([]byte{4}, make([]byte, 64)...)) + `"}`,
	} {
		f.check(t, device(bad), 422)
	}
	key := base64.StdEncoding.EncodeToString(publicKey(t))
	for _, valid := range []string{"null", `{"version":1,"mode":"hidden"}`, `{"version":1,"mode":"full","public_key":"` + key + `"}`} {
		f.check(t, device(valid), 503)
	}
	f.check(t, req("PUT", devicePath, "web", id, `{"token":"`+token+`"}`, ""), 403)
	f.check(t, req("PUT", voipPath, "ios", id, `{"device_secret":"`+secret+`","token":"`+token+`"}`, ""), 503)
	f.check(t, req("PUT", voipPath, "ios", id, `{"device_secret":"`+strings.ToUpper(secret)+`"}`, ""), 422)
	f.check(t, req("PUT", voipPath, "ios", id, `{"device_secret":"`+secret+`","token":"a"}`, ""), 422)
	f.check(t, req("PUT", voipPath, "ios", id, `{"device_secret":"`+secret+`","token":"`+strings.Repeat("12", 257)+`"}`, ""), 422)
}

func TestPrivateInvitationValidation(t *testing.T) {
	f := setup(t)
	post := func(path, token, body string, want int) {
		r := httptest.NewRequest("POST", "/internal/voip/"+path, strings.NewReader(body))
		r.Header.Set("X-Internal-Token", token)
		f.check(t, r, want)
	}
	for _, path := range []string{"verify", "ring"} {
		post(path, internal, "{}", 403)
		post(path, voipKey, "{}", 422)
	}
	body := `{"account_id":"` + uuid.NewString() + `","call_id":"` + uuid.NewString() + `","expires_at":"2030-01-01T10:00:00Z","exclude_sessions":[]`
	post("ring", voipKey, body+"}", 204)
	post("ring", voipKey, body+`,"requested_media":"video"}`, 204)
	post("ring", voipKey, body+`,"requested_media":null}`, 422)
	post("ring", voipKey, strings.Replace(body, "[]", "null", 1)+"}", 422)
	post("ring", voipKey, strings.Replace(body, "Z", "", 1)+"}", 422)
}

func TestOptInBoundaries(t *testing.T) {
	start := time.Now().UTC()
	changed := start.Add(time.Minute)
	b := (boundaries{}).change(events{Security: true, Call: true}, start, changed)
	if b.Message != nil || b.Membership != nil || *b.Call != changed || *b.Security != start {
		t.Fatal("invalid transition from legacy opt-in")
	}
	next := changed.Add(time.Minute)
	b = b.change(events{Message: true, Security: true}, start, next)
	if *b.Message != next || *b.Security != start || b.Call != nil {
		t.Fatal("stale category permission restored")
	}
}

package push

import (
	"bytes"
	"context"
	"crypto/ecdh"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"math/big"
	"net/http"
	"net/netip"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/google/uuid"
)

type roundTrip func(*http.Request) (*http.Response, error)

func (f roundTrip) RoundTrip(req *http.Request) (*http.Response, error) {
	defer req.Body.Close()
	return f(req)
}

func response(code int, body string) (*http.Response, error) {
	if code == 0 {
		return nil, errors.New("mock transport")
	}
	return &http.Response{StatusCode: code, Header: http.Header{"Retry-After": {"42"}, "Location": {"https://invalid.example"}}, Body: io.NopCloser(strings.NewReader(body))}, nil
}

func temporaryKey(t *testing.T, path string) *ecdsa.PrivateKey {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	encoded, err := x509.MarshalPKCS8PrivateKey(key)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: encoded}), 0600); err != nil {
		t.Fatal(err)
	}
	return key
}

func verifyJWT(t *testing.T, token string, key *ecdsa.PrivateKey) (Payload, Payload) {
	t.Helper()
	parts := strings.Split(token, ".")
	if len(parts) != 3 {
		t.Fatal("missing JWT")
	}
	sig, err := b64.DecodeString(parts[2])
	if err != nil || len(sig) != 64 {
		t.Fatal("wrong signature size")
	}
	hash := sha256.Sum256([]byte(parts[0] + "." + parts[1]))
	if !ecdsa.Verify(&key.PublicKey, hash[:], new(big.Int).SetBytes(sig[:32]), new(big.Int).SetBytes(sig[32:])) {
		t.Fatal("invalid provider JWT")
	}
	decode := func(s string) Payload {
		raw, err := b64.DecodeString(s)
		var v Payload
		if err != nil || json.Unmarshal(raw, &v) != nil {
			t.Fatal("invalid JWT fields")
		}
		return v
	}
	header := decode(parts[0])
	if header["alg"] != "ES256" {
		t.Fatal("wrong signing algorithm")
	}
	return header, decode(parts[1])
}

func apple(t *testing.T) *APNS {
	t.Helper()
	set := func(key, value string) { t.Setenv("SIMPLECHAT_APNS_"+key, value) }
	for _, key := range []string{"ENVIRONMENT", "BUNDLE_ID", "TEAM_ID", "KEY_ID", "KEY_FILE"} {
		set(key, "")
	}
	if a, err := APNSFromEnv(); a != nil || err != nil {
		t.Fatal("APNs should be disabled")
	}
	set("ENVIRONMENT", "sandbox")
	if _, err := APNSFromEnv(); err == nil {
		t.Fatal("partial configuration accepted")
	}
	set("BUNDLE_ID", "example.chat")
	set("TEAM_ID", "1234567890")
	set("KEY_ID", "ABCDEFGHIJ")
	path := filepath.Join(t.TempDir(), "test.p8")
	set("KEY_FILE", path)
	if _, err := APNSFromEnv(); err == nil || strings.Contains(err.Error(), path) {
		t.Fatal("missing signing key not handled safely")
	}
	temporaryKey(t, path)
	a, err := APNSFromEnv()
	if err != nil {
		t.Fatal(err)
	}
	tr := a.transport.(*http.Transport)
	if !tr.Protocols.HTTP2() || tr.Protocols.HTTP1() || tr.Proxy != nil {
		t.Fatal("expected APNs HTTP/2 only")
	}
	t.Cleanup(a.Close)
	return a
}

func TestAPNSToken(t *testing.T) {
	a := apple(t)
	first, err := a.token(1000)
	if err != nil {
		t.Fatal(err)
	}
	header, claims := verifyJWT(t, first, a.key)
	if header["kid"] != a.keyID || claims["iss"] != a.teamID || claims["iat"] != float64(1000) {
		t.Fatal("unexpected APNs claims")
	}
	if next, _ := a.token(3699); next != first {
		t.Fatal("premature refresh")
	}
	var group sync.WaitGroup
	for range 8 {
		group.Go(func() {
			if next, err := a.token(3700); err != nil || next == first {
				t.Error("did not refresh")
			}
		})
	}
	group.Wait()
}

func TestAPNSTopics(t *testing.T) {
	a := apple(t)
	token := strings.Repeat("cf", 32)
	job, call := uuid.New(), uuid.New()
	until := time.Now().UTC().Truncate(time.Second).Add(time.Hour)
	var data Payload
	var headers http.Header
	a.transport = roundTrip(func(req *http.Request) (*http.Response, error) {
		if req.URL.String() != "https://api.sandbox.push.apple.com/3/device/"+token || req.Method != "POST" || req.Header.Get("apns-id") != job.String() || req.Header.Get("apns-priority") != "10" {
			t.Fatal("incorrect APNs addressing")
		}
		verifyJWT(t, strings.TrimPrefix(req.Header.Get("Authorization"), "bearer "), a.key)
		headers = req.Header
		data = nil
		if json.NewDecoder(req.Body).Decode(&data) != nil {
			t.Fatal("bad body")
		}
		return response(200, "")
	})
	check := func(o Outcome, kind, suffix, expiry string) {
		t.Helper()
		if o != (Outcome{}) || headers.Get("apns-push-type") != kind || headers.Get("apns-topic") != a.topic+suffix || headers.Get("apns-expiration") != expiry {
			t.Fatal("wrong topic or expiration", o)
		}
	}
	check(a.Send(t.Context(), job, token, Payload{"aps": Payload{}}), "alert", "", "0")
	check(a.SendVoIP(t.Context(), job, token, call, until, true), "voip", ".voip", "0")
	if len(data) != 4 || data["requested_media"] != "video" || data["call_id"] != call.String() || data["expires_at"] != until.Format("2006-01-02T15:04:05-07:00") {
		t.Fatal("wrong PushKit payload")
	}
	check(a.SendVoIP(t.Context(), job, token, call, until, false), "voip", ".voip", "0")
	if _, ok := data["requested_media"]; ok {
		t.Fatal("unexpected video")
	}
	check(a.SendAdmission(t.Context(), job, token, until.Unix(), true), "liveactivity", ".push-type.liveactivity", fmt.Sprint(until.Unix()))
	if aps := data["aps"].(Payload); aps["event"] != "update" || aps["alert"] == nil || aps["content-state"].(Payload)["status"] != "approved" {
		t.Fatal("missing approval")
	}
	check(a.SendAdmission(t.Context(), job, token, 0, true), "liveactivity", ".push-type.liveactivity", "0")
	if aps := data["aps"].(Payload); aps["event"] != "end" || aps["alert"] != nil || aps["dismissal-date"] == nil {
		t.Fatal("activity did not end")
	}
}

func TestAPNSErrors(t *testing.T) {
	a := apple(t)
	for _, tc := range []struct {
		code   int
		reason string
		want   Outcome
	}{
		{0, "", Outcome{Error: "transport", Retry: true}},
		{410, "Unregistered", Outcome{Error: "invalid_token", Invalid: true}},
		{400, "BadDeviceToken", Outcome{Error: "invalid_token", Invalid: true}},
		{400, "DeviceTokenNotForTopic", Outcome{Error: "invalid_token", Invalid: true}},
		{403, "private response", Outcome{Error: "apns_403"}},
		{403, "ExpiredProviderToken", Outcome{Error: "expired_provider_token", Retry: true}},
		{429, "", Outcome{Error: "apns_429", Retry: true}},
		{503, "", Outcome{Error: "apns_503", Retry: true, MinimumDelay: 900}},
		{307, "", Outcome{Error: "apns_307"}},
	} {
		a.transport = roundTrip(func(*http.Request) (*http.Response, error) { return response(tc.code, `{"reason":"`+tc.reason+`"}`) })
		actual := a.Send(t.Context(), uuid.New(), strings.Repeat("cc", 32), Payload{})
		if actual != tc.want || (a.bearer == "") != (tc.reason == "ExpiredProviderToken") {
			t.Fatalf("APNs %d produced %+v", tc.code, actual)
		}
	}
}

func browser(t *testing.T) (Subscription, *ecdh.PrivateKey) {
	t.Helper()
	priv, err := ecdh.P256().GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	auth := make([]byte, 16)
	rand.Read(auth)
	return Subscription{Endpoint: "https://fcm.googleapis.com/push/token?x=1&y=2", P256dh: b64.EncodeToString(priv.PublicKey().Bytes()), Auth: b64.EncodeToString(auth)}, priv
}

func TestSubscription(t *testing.T) {
	sub, _ := browser(t)
	data := sub.Encode()
	if strings.Contains(fmt.Sprint(sub), "token") || !bytes.Contains(data, []byte(sub.Endpoint)) {
		t.Fatal("subscription redaction or serialization")
	}
	if decoded, err := DecodeSubscription(data); err != nil || decoded != sub {
		t.Fatal("cannot read subscription")
	}
	hash := sha256.Sum256([]byte("web:" + sub.Endpoint))
	if !bytes.Equal(sub.Digest(), hash[:]) {
		t.Fatal("unrecognized endpoint digest")
	}
	for _, endpoint := range []string{"http://fcm.googleapis.com/a", "https://fcm.googleapis.com.example.org/a", "https://fcm.googleapis.com@bad.example/a", "https://fcm.googleapis.com:444/a", "https://fcm.googleapis.com/a#b", "https://fcm.googleapis.com/abc\n", "https://push.apple.com/3/device/secret", "https://localhost/a", "https://[::1]/a", "https://fcm.googleapis.com/" + strings.Repeat("a", 2048), "https://web.push.apple.com/?query"} {
		sub.Endpoint = endpoint
		if sub.Validate() == nil {
			t.Error("accepted invalid address")
		}
	}
	for _, endpoint := range []string{"https://web.push.apple.com/Q", "https://updates.push.services.mozilla.com/wpush/v2/x", "https://wns2-abc.notify.windows.com/w/?token=xyz", "https://fcm.googleapis.com/fcm/send/z"} {
		sub.Endpoint = endpoint
		if sub.Validate() != nil {
			t.Error("denied valid provider")
		}
	}
	sub.P256dh = b64.EncodeToString(append([]byte{4}, make([]byte, 64)...))
	if _, err := DecodeSubscription(sub.Encode()); err == nil {
		t.Fatal("invalid subscription point")
	}
	if _, err := DecodeSubscription([]byte("[]")); err == nil {
		t.Fatal("malformed subscription")
	}
}

func TestDestination(t *testing.T) {
	good := netip.MustParseAddr("1.1.1.1")
	for _, ip := range []string{"127.0.0.1", "::1", "169.254.169.254", "10.0.0.1", "224.0.0.1", "::ffff:127.0.0.1", "100.64.0.1", "2001:db8::1", "64:ff9b::a00:1", "192.0.2.1"} {
		if _, err := destination([]netip.Addr{good, netip.MustParseAddr(ip)}); err == nil {
			t.Fatal("trusted mixed DNS answer")
		}
	}
	if got, err := destination([]netip.Addr{netip.MustParseAddr("2606:4700:4700::1111"), good}); err != nil || got != good {
		t.Fatal("did not prefer IPv4")
	}
	if _, err := destination(nil); err == nil {
		t.Fatal("missing DNS result")
	}
	if _, err := dialPush(context.Background(), "tcp", "localhost:444"); !errors.Is(err, errSubscription) {
		t.Fatal("unexpected push port")
	}
}

func web(t *testing.T) *Web {
	t.Helper()
	set := func(key, value string) { t.Setenv("SIMPLECHAT_WEB_PUSH_"+key, value) }
	set("MODE", "off")
	if w, err := WebFromEnv(); w != nil || err != nil || w.Policy().Allows(uuid.New(), nil) {
		t.Fatal("Web Push should be disabled")
	}
	dir := t.TempDir()
	temporaryKey(t, filepath.Join(dir, "old.pem"))
	active := temporaryKey(t, filepath.Join(dir, "active.pem"))
	set("MODE", "pilot")
	set("KEYS_DIR", dir)
	set("SUBJECT", "mailto:operator@example.org")
	set("ENABLED_SINCE", "2026-01-01T00:00:00Z")
	set("KEY_ID", "active")
	set("ACCOUNTS", "")
	if _, err := WebFromEnv(); err == nil {
		t.Fatal("accepted empty pilot")
	}
	id := uuid.New()
	set("ACCOUNTS", id.String())
	w, err := WebFromEnv()
	if err != nil {
		t.Fatal(err)
	}
	p := w.Policy()
	before := p.EnabledSince.Add(-time.Microsecond)
	if p.PublicKey != publicKey(active) || !p.Allows(id, p.EnabledSince) || p.Allows(id, &before) || p.Allows(uuid.New(), nil) {
		t.Fatal("wrong policy")
	}
	tr := w.transport.(*http.Transport)
	if tr.Proxy != nil || tr.DialContext == nil || !tr.DisableKeepAlives || tr.Protocols.HTTP2() {
		t.Fatal("unsafe web transport")
	}
	t.Cleanup(w.Close)
	return w
}

func TestWebRequest(t *testing.T) {
	w := web(t)
	sub, _ := browser(t)
	var calls int
	w.transport = roundTrip(func(req *http.Request) (*http.Response, error) {
		calls++
		if req.Host != "fcm.googleapis.com" || req.Header.Get("TTL") != "300" || req.Header.Get("Urgency") != "high" || req.Header.Get("Content-Encoding") != "aes128gcm" || req.Header.Get("Cookie") != "" {
			t.Fatal("wrong web request")
		}
		token, key, _ := strings.Cut(strings.TrimPrefix(req.Header.Get("Authorization"), "vapid t="), ", k=")
		if key != publicKey(w.keys["old"]) {
			t.Fatal("wrong VAPID key")
		}
		_, claims := verifyJWT(t, token, w.keys["old"])
		if claims["aud"] != "https://fcm.googleapis.com" || claims["sub"] != w.subject || int64(claims["exp"].(float64)) < time.Now().Unix()+3500 {
			t.Fatal("wrong VAPID claims")
		}
		data, err := io.ReadAll(req.Body)
		if err != nil || len(data) > 4096 || bytes.Contains(data, []byte("private text")) {
			t.Fatal("bad web body")
		}
		return response(201, "")
	})
	p := Payload{"kind": "incoming_call", "body": "private text"}
	if o := w.Send(t.Context(), sub, "old", p, 500); o != (Outcome{}) {
		t.Fatal(o)
	}
	if w.Send(t.Context(), sub, "revoked", p, 30).Error != "web_authorization" || w.Send(t.Context(), sub, "old", p, 0).Error != "web_expired" || calls != 1 {
		t.Fatal("incorrect routing")
	}
	p["body"] = strings.Repeat("я", 2500)
	if raw, err := webBody(p); err != nil || string(raw) != `{"kind":"incoming_call"}` || p["body"] == nil {
		t.Fatal("missing size fallback")
	}
	if _, err := webBody(Payload{"x": p["body"]}); err == nil {
		t.Fatal("accepted giant push")
	}
}

func TestWebStatus(t *testing.T) {
	w := web(t)
	sub, _ := browser(t)
	for code, want := range map[int]Outcome{
		0:   {Error: "web_transport", Retry: true},
		307: {Error: "web_307"}, 400: {Error: "web_400"}, 401: {Error: "web_authorization"}, 403: {Error: "web_authorization"},
		404: {Error: "web_unsubscribed", Invalid: true}, 410: {Error: "web_unsubscribed", Invalid: true},
		408: {Error: "web_408", Retry: true, MinimumDelay: 42}, 429: {Error: "web_429", Retry: true, MinimumDelay: 42}, 500: {Error: "web_500", Retry: true, MinimumDelay: 42},
	} {
		w.transport = roundTrip(func(*http.Request) (*http.Response, error) { return response(code, "private provider details") })
		if got := w.Send(t.Context(), sub, "active", Payload{}, 10); got != want {
			t.Errorf("Web Push %d produced %+v", code, got)
		}
	}
	sub.Endpoint = "https://web.push.apple.com/abc"
	w.transport = roundTrip(func(*http.Request) (*http.Response, error) { return response(404, "") })
	if o := w.Send(t.Context(), sub, "active", Payload{}, 10); o.Invalid || o.Error != "web_404" {
		t.Fatal("removed Apple device on ambiguous 404")
	}
	now := time.Now().UTC()
	if retryAfter(now.Add(time.Minute).Format(http.TimeFormat), now) != 60 || retryAfter("bad", now) != 0 || retryAfter("999999", now) != 86400 {
		t.Fatal("bad retry delay")
	}
}

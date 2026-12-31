package push

import (
	"bytes"
	"crypto/hpke"
	"encoding/base64"
	"encoding/json"
	"os"
	"os/exec"
	"strings"
	"testing"

	"github.com/google/uuid"
)

func TestTemplates(t *testing.T) {
	for _, c := range []struct {
		kind, content string
		expected      fields
	}{
		{"message", `{"author":"Анна","group_title":"Поход","kind":"file","text":"Список вещей","is_reply":false,"has_link":false}`, fields{"Поход", "Анна · Файл — Список вещей"}},
		{"message", `{"author":"Анна","group_title":null,"kind":"text","text":"https://private.example","is_reply":true,"has_link":true}`, fields{"Анна", "Ответ · Ссылка"}},
		{"message", `{"author":"Анна","group_title":null,"kind":"text","text":"","is_reply":false,"has_link":false}`, fields{"Анна", "Новое сообщение"}},
		{"membership", `{"group_title":"Поход","name":"Анна","action":"joined"}`, fields{"Поход", "Новый участник — Анна"}},
		{"membership", `{"group_title":"Поход","name":"Анна","action":"removed"}`, fields{"Поход", "Анна больше не в группе"}},
		{"security", `{"device":"Safari на macOS"}`, fields{"Новый вход в SimpleChat", "Safari на macOS. Если это не вы, проверьте устройства."}},
		{"security", `{"device":"untrusted browser"}`, fields{"Новый вход в SimpleChat", "Если это не вы, проверьте устройства."}},
	} {
		result, _, err := display(c.kind, []byte(c.content))
		if err != nil || result != c.expected {
			t.Fatalf("bad %s fields %+v", c.kind, result)
		}
	}
	prefix := strings.Repeat("ю", 158)
	for _, cluster := range []string{"👩‍👩‍👧‍👦", "🧑🏽‍💻", "🇮🇸", "e\u0301", "☀️", "1️⃣"} {
		if got := line(prefix+cluster+" см. https://a.test?secret=hidden", 160, ""); got != prefix+"…" {
			t.Errorf("cut cluster %s", cluster)
		}
	}
	if data := CallDisplay("Анна\n  <a href=\"https://a.example/private\">secret</a>", true); data["title"] != "Входящий видеозвонок" || data["body"] != "Анна" {
		t.Fatal("unsafe caller")
	}
	if data := CallDisplay("https://a.example", false); data["body"] != "SimpleChat" {
		t.Fatal("unsafe fallback")
	}
}

func TestRoutingAndDisclosure(t *testing.T) {
	account, member, chat, job, device := uuid.New(), uuid.New(), uuid.New(), uuid.New(), uuid.New()
	_, priv := browser(t)
	sk, err := hpke.NewDHKEMPrivateKey(priv)
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct{ kind, alert, target, title string }{
		{"security", `{"login":true,"content":{"device":"iPhone"}}`, "21", "Новый вход в SimpleChat"},
		{"membership", `{"chat_id":"` + chat.String() + `","content":{"group_title":"Поход","name":"Анна","action":"joined"}}`, chat.String() + "|" + member.String(), "Поход"},
		{"message", `{"chat_id":"` + chat.String() + `","content":{"author":"Анна","group_title":null,"kind":"voice","text":"Буду","is_reply":false,"has_link":false}}`, chat.String() + "|" + member.String(), "Анна"},
	} {
		run := func(revision string, detailed bool, key []byte) Payload {
			t.Helper()
			data, err := BuildPayload(tc.kind, []byte(tc.alert), member, 21, job, device, revision, detailed, key, account)
			if err != nil {
				t.Fatal(err)
			}
			return data
		}
		web := run("revision", true, nil)
		if web["title"] != tc.title || web["job_id"] != job.String() || web["binding_id"] != device.String() || web["revision"] != "revision" || web["kind"] != tc.kind || web["v"] != 1 || web["aps"] != nil {
			t.Fatal("incorrect Web Push routing")
		}
		if hidden := run("revision", false, nil); hidden["title"] != nil || hidden["body"] != nil {
			t.Fatal("web preview not withheld")
		}
		if neutral := run("", true, make([]byte, 65)); neutral["preview"] != nil || neutral["aps"].(Payload)["mutable-content"] != nil {
			t.Fatal("added an unusable iOS preview")
		}
		data := run("", true, priv.PublicKey().Bytes())
		wire, err := compact(data)
		if err != nil || data["aps"].(Payload)["mutable-content"] != 1 || data["kind"] != tc.kind || len(wire) > 4096 {
			t.Fatal("invalid APNs payload")
		}
		for _, value := range []string{"Анна", "Буду", "Поход", "iPhone", account.String()} {
			if bytes.Contains(wire, []byte(value)) {
				t.Fatal("leaked private APNs content")
			}
		}
		encrypted, err := base64.StdEncoding.DecodeString(data["preview"].(Payload)["ciphertext"].(string))
		if err != nil {
			t.Fatal(err)
		}
		info := []byte("simplechat.push.v1|" + account.String() + "|" + tc.kind + "|" + tc.target)
		plain, err := hpke.Open(sk, hpke.HKDFSHA256(), hpke.AES256GCM(), info, encrypted)
		var v fields
		if err != nil || json.Unmarshal(plain, &v) != nil || v.Title != tc.title || v.Body != web["body"] {
			t.Fatal("iOS preview does not match")
		}
		if _, err := hpke.Open(sk, hpke.HKDFSHA256(), hpke.AES256GCM(), append(info, 0), encrypted); err == nil {
			t.Fatal("expected destination binding")
		}
	}
}

func TestInvalidProjection(t *testing.T) {
	for _, tc := range []struct{ kind, alert string }{
		{"unknown", `{"content":null}`},
		{"security", `{"login":false}`},
		{"security", `{"content":null}`},
		{"membership", `{"chat_id":"` + uuid.NewString() + `","content":{"group_title":"Test","name":"User","action":"other"}}`},
		{"message", `{"content":null}`},
		{"message", `{"chat_id":"` + uuid.NewString() + `","content":{"author":"User"}}`},
	} {
		if _, err := BuildPayload(tc.kind, []byte(tc.alert), uuid.New(), 7, uuid.New(), uuid.New(), "revision", true, nil, uuid.New()); err == nil {
			t.Fatal("accepted invalid alert")
		}
	}
	if _, err := BuildPayload("security", []byte(`{"login":false,"content":null}`), uuid.Nil, 1<<53, uuid.New(), uuid.New(), "revision", true, nil, uuid.New()); err == nil {
		t.Fatal("unsafe JavaScript integer")
	}
}

func TestPreviewBudget(t *testing.T) {
	_, priv := browser(t)
	view, msg, err := display("message", []byte(`{"author":"Анна","group_title":null,"kind":"text","text":"`+strings.Repeat("🙂", 160)+`","is_reply":false,"has_link":false}`))
	if err != nil {
		t.Fatal(err)
	}
	p := Payload{"aps": Payload{}, "extra": strings.Repeat("a", 3300)}
	result := preview(p, "info", priv.PublicKey().Bytes(), view, msg)
	if raw, _ := compact(result); len(raw) > maxAPNS || result["preview"] == nil {
		t.Fatal("no short preview")
	}
	p["extra"] = strings.Repeat("a", 4000)
	if result := preview(p, "info", priv.PublicKey().Bytes(), view, msg); result["preview"] != nil {
		t.Fatal("no neutral fallback")
	}
}

// Optional wire check with the existing backend's independent libraries.
// Only disposable, locally generated keys cross this process boundary.
func TestPythonInteroperability(t *testing.T) {
	python := os.Getenv("SIMPLECHAT_TEST_PUSH_PYTHON")
	if python == "" {
		t.Skip("set SIMPLECHAT_TEST_PUSH_PYTHON to the backend virtualenv interpreter")
	}
	sub, priv := browser(t)
	value := fields{"Заголовок", "Содержимое"}
	encoded, _ := compact(value)
	record, err := encrypt(sub, encoded)
	if err != nil {
		t.Fatal(err)
	}
	sealed := preview(Payload{"aps": Payload{}}, "info", priv.PublicKey().Bytes(), value, nil)
	input, err := compact(Payload{"record": record, "auth": sub.Auth, "preview": sealed["preview"], "key": priv.Bytes(), "expected": value})
	if err != nil {
		t.Fatal(err)
	}
	cmd := exec.CommandContext(t.Context(), python, "-I", "-c", `
import base64, json, sys, http_ece
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.hpke import AEAD, KDF, KEM, Suite
data = json.load(sys.stdin)
key = ec.derive_private_key(int.from_bytes(base64.b64decode(data["key"]), "big"), ec.SECP256R1())
record = base64.b64decode(data["record"])
auth = base64.urlsafe_b64decode(data["auth"] + "==")
raw = http_ece.decrypt(record, private_key=key, auth_secret=auth, version="aes128gcm")
assert json.loads(raw) == data["expected"]
suite = Suite(KEM.P256, KDF.HKDF_SHA256, AEAD.AES_256_GCM)
sealed = base64.b64decode(data["preview"]["ciphertext"])
assert json.loads(suite.decrypt(sealed, key, b"info")) == data["expected"]
`)
	cmd.Stdin = bytes.NewReader(input)
	if output, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("wire compatibility: %s (%v)", output, err)
	}
}

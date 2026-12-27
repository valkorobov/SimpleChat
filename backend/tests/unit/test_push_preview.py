"""Content and encryption tests use disposable keys and no Apple services."""

import base64
import json
from uuid import uuid4

import httpx
import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric.ec import SECP256R1, generate_private_key
from cryptography.hazmat.primitives.hpke import AEAD, KDF, KEM, Suite
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from simplechat.notifications.application.content import (
    MembershipContent,
    display_fields,
    message_content,
    security_content,
)
from simplechat.notifications.application.delivery import (
    Alert,
    MembershipAlert,
    MessageAlert,
    SecurityAlert,
    neutral_payload,
)
from simplechat.notifications.infrastructure.preview import with_preview


@pytest.mark.parametrize(
    ("group", "kind", "is_reply", "text", "expected"),
    [
        (None, "text", False, "Завтра?", "Завтра?"),
        ("Поход", "text", False, "У\n  вокзала", "Анна — У вокзала"),
        ("Поход", "file", False, "Список вещей", "Анна · Файл — Список вещей"),
        (None, "video", False, "", "Видео"),
        (None, "file", True, "", "Ответ · Файл"),
        (None, "sticker", False, "", "Стикер"),
        (None, "text", False, "(https://example.test/a_(b))", "Ссылка"),
        (None, "text", False, "[http://[::1]]", "Ссылка"),
        (None, "text", False, "https://owner:password@localhost", "Новое сообщение"),
        (None, "text", True, "Привет!", "Ответ — Привет!"),
        (
            "Поход",
            "photo",
            True,
            "Здесь «HTTPS://Пример.рф:443/путь?a=1» и тут http://[::1]:8080/",
            "Анна · Ответ · Фото · Ссылка — Здесь и тут",
        ),
    ],
)
def test_preview_composes_current_text_and_labels(
    group: str | None, kind: str, is_reply: bool, text: str, expected: str
) -> None:
    content = message_content(
        author="А\u202eнна", group_title=group, kind=kind, text=text, is_reply=is_reply
    )
    assert display_fields(content) == {"title": group or "Анна", "body": expected}


@pytest.mark.parametrize(
    "invalid",
    [
        "https://user:password@host.test",
        "https://x.test:99999/",
        "https://test:bad/path",
        "https://a.test/%xy",
        "https://a.test/\u202eabc",
        "http://127.1",
        "https://2130706433",
        "https://-bad.test",
        "https://bad..test",
        "https://[:::]",
        "prefixhttps://a.test",
        '<a href="https://a.test">https://b.test</a>',
        "https:///path",
    ],
)
def test_mask_unsafe_url_like_text_without_marking_it_as_a_link(invalid: str) -> None:
    content = message_content(
        author="Анна", group_title=None, kind="text", text=f"Смотри {invalid}", is_reply=False
    )
    assert not content.has_link
    assert content.text == "Смотри"


def test_ignore_mention_inside_a_link() -> None:
    text = "📍 https://example.test/@anya"
    content = message_content(
        author="Анна",
        group_title="Группа",
        kind="text",
        text=text,
        is_reply=False,
        mentions=[{"start": text.index("@"), "end": len(text)}],
    )
    assert not content.has_link
    assert content.text == "📍"


@pytest.mark.parametrize("cluster", ["👩‍👩‍👧‍👦", "🧑🏽‍💻", "🇮🇸", "e\u0301", "☀️", "1️⃣"])
def test_detect_links_beyond_preview_and_truncate_before_emoji(cluster: str) -> None:
    prefix = "ю" * 158
    content = message_content(
        author="Анна",
        group_title=None,
        kind="text",
        text=prefix + cluster + " см. https://a.test?secret=hidden",
        is_reply=False,
    )
    assert content.has_link
    assert content.text == prefix + "…"


def test_group_and_login_templates_discard_untrusted_display_values() -> None:
    assert display_fields(MembershipContent("Поход", "Анна", "joined")) == {
        "title": "Поход",
        "body": "Новый участник — Анна",
    }
    assert display_fields(MembershipContent("Поход", "Анна", "removed"))["body"] == (
        "Анна больше не в группе"
    )
    assert display_fields(security_content("Safari", "macOS")) == {
        "title": "Новый вход в SimpleChat",
        "body": "Safari на macOS. Если это не вы, проверьте устройства.",
    }
    assert security_content("iPhone", "iOS 26").device == "iPhone"
    assert security_content("Chrome", "malicious.example").device == "Chrome"
    assert security_content("untrusted browser", "iOS").device is None


def test_encrypted_preview_binds_account_kind_and_destination() -> None:
    private = generate_private_key(SECP256R1())
    public = private.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    suite = Suite(KEM.P256, KDF.HKDF_SHA256, AEAD.AES_256_GCM)
    account, chat, membership = uuid4(), uuid4(), uuid4()
    content = message_content(
        author="Анна", group_title="Поход", text="Буду", kind="text", is_reply=False
    )
    cases: list[tuple[Alert, str]] = [
        (MessageAlert(chat, content), f"message|{chat}|{membership}"),
        (
            MembershipAlert(chat, MembershipContent("Поход", "Анна", "joined")),
            f"membership|{chat}|{membership}",
        ),
        (SecurityAlert(True, security_content("Safari", "macOS")), "security|21"),
    ]
    for alert, target in cases:
        payload = neutral_payload(alert, membership, 21)
        assert alert.content is not None
        sealed = with_preview(payload, alert.content, public, account)
        neutral, preview = payload["aps"], sealed["preview"]
        assert isinstance(neutral, dict) and isinstance(preview, dict)
        assert sealed["aps"] == {**neutral, "mutable-content": 1}
        assert preview["version"] == 1
        ciphertext = base64.b64decode(preview["ciphertext"], validate=True)
        info = f"simplechat.push.v1|{account}|{target}".encode()
        cleartext = suite.decrypt(ciphertext, private, info)
        assert json.loads(cleartext) == display_fields(alert.content)
        assert sealed != with_preview(payload, alert.content, public, account)
        wire = json.dumps(sealed, ensure_ascii=False)
        for secret in ("Анна", "Поход", "Буду", "Safari", str(account)):
            assert secret not in wire
        with pytest.raises(InvalidTag):
            suite.decrypt(ciphertext, private, f"simplechat.push.v1|{uuid4()}|{target}".encode())
        with pytest.raises(InvalidTag):
            suite.decrypt(ciphertext, private, info + b"-other")


def test_size_budget_and_fallback() -> None:
    private = generate_private_key(SECP256R1())
    public = private.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    account = uuid4()
    content = message_content(
        author="🙂" * 80, group_title="🥾" * 100, text="🚋" * 160, kind="photo", is_reply=True
    )
    payload = neutral_payload(MessageAlert(uuid4(), content), uuid4(), None)
    assert with_preview(payload, None, public, account) == payload
    for key in [None, b"wrong", bytes(65)]:
        assert with_preview(payload, content, key, account) == payload

    def size(obj: dict[str, object]) -> int:
        return len(httpx.Request("POST", "https://local.test", json=obj).content)

    full_size = size(with_preview(payload, content, public, account))
    assert full_size <= 4096
    # A future routing field may leave room only for the shortened preview.
    crowded = {**payload, "extra": "a" * (4096 - full_size)}
    shorter = with_preview(crowded, content, public, account)
    assert "preview" in shorter and size(shorter) <= 4096
    no_space = {**payload, "extra": "a" * 3600}
    assert size(no_space) <= 4096
    assert with_preview(no_space, content, public, account) == no_space

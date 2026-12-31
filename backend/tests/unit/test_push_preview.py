"""Chat and Identity sanitize content before responding to Notifications."""

import pytest

from simplechat.bootstrap.push_content import message_content, security_content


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


def test_login_device_name_is_allowlisted() -> None:
    assert security_content("Safari", "macOS").device == "Safari на macOS"
    assert security_content("iPhone", "iOS 26").device == "iPhone"
    assert security_content("Chrome", "malicious.example").device == "Chrome"
    assert security_content("untrusted browser", "iOS").device is None

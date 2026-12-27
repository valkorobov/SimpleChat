"""Short display fields for an authorized push. No original quote or attachment data."""

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from ipaddress import IPv4Address
from typing import Any, Literal
from urllib.parse import urlsplit


@dataclass(frozen=True, slots=True, repr=False)
class MessageContent:
    author: str
    group_title: str | None
    kind: str
    text: str
    is_reply: bool
    has_link: bool


@dataclass(frozen=True, slots=True, repr=False)
class MembershipContent:
    group_title: str
    name: str
    action: Literal["joined", "removed"]


@dataclass(frozen=True, slots=True, repr=False)
class SecurityContent:
    device: str | None


type Content = MessageContent | MembershipContent | SecurityContent

_MEDIA = {
    "voice": "Голосовое сообщение",
    "photo": "Фото",
    "video": "Видео",
    "file": "Файл",
    "sticker": "Стикер",
}
_BROWSERS = {"Safari", "Chrome", "Edge", "Firefox", "Opera", "Браузер"}
_SYSTEMS = {"macOS", "iOS", "iPadOS", "Android", "Windows", "ChromeOS", "Linux"}
_HTTP = re.compile(r"https?://", re.IGNORECASE)

# Match the chat client's word boundaries. Ignore links inside pasted HTML and
# words containing an explicit mention, even when the URL prefix is valid.
_TOKENS = re.compile(
    r"<([a-z][\w-]*)(?:\s[^>]*)?>.*?</\1\s*>|<[a-z!/?][^>]*>?|[^\s<]+",
    re.IGNORECASE | re.DOTALL,
)
_QUOTES = "\"'«»“”„‘’‹›"
_INVALID_URL = re.compile(
    r'[\\<>"\x00-\x1f\x7f\u200b\u202a-\u202e\u2066-\u2069]|%(?![0-9a-fA-F]{2})'
)


def _is_link(token: str) -> bool:
    address = token.lstrip(_QUOTES + "([{（【").rstrip(_QUOTES + ".,;:!?…。，、；：！？)}）】")
    if not _HTTP.match(address) or _INVALID_URL.search(address):
        return False
    # A closing square bracket can belong to an IPv6 literal.
    if address.endswith("]"):
        prefix = address.rstrip("]")
        unmatched = max(0, prefix.count("[") - prefix.count("]"))
        address = address[: len(prefix) + unmatched]
    try:
        url = urlsplit(address)
        if not url.hostname or url.port == 0 or "@" in url.netloc or "%" in url.netloc:
            return False
        if url.netloc.startswith("["):
            return ":" in url.hostname
        host = url.hostname.encode("idna").decode("ascii").removesuffix(".")
        if re.fullmatch(r"(?:[0-9]+|0x[0-9a-f]+)", host.split(".")[-1], re.I):
            return str(IPv4Address(host)) == host
        return len(host) <= 253 and all(
            re.fullmatch("[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in host.split(".")
        )
    except ValueError:
        return False


def _has_link(text: str, mentions: Sequence[Mapping[str, Any]]) -> bool:
    if not _HTTP.search(text):
        return False
    for token in _TOKENS.finditer(text):
        start, end = token.span()
        if (start and not text[start - 1].isspace()) or text[end : end + 1] == "<":
            continue
        if _is_link(token.group()) and not any(
            start < item["end"] and item["start"] < end for item in mentions
        ):
            return True
    return False


def _continuation(char: str) -> bool:
    return (
        unicodedata.category(char).startswith("M")
        or char == "\u200d"
        or "\U0001f3fb" <= char <= "\U0001f3ff"
        or "\U000e0020" <= char <= "\U000e007f"
    )


def truncate_preview(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    # Reserve one code point for the ellipsis. Keep marks, emoji modifiers,
    # joiner sequences and pairs of regional indicators with their base.
    end = limit - 1
    while end and (_continuation(text[end]) or text[end - 1] == "\u200d"):
        end -= 1
    start = end
    while start and "\U0001f1e6" <= text[start - 1] <= "\U0001f1ff":
        start -= 1
    end -= (end - start) % 2
    return text[:end].rstrip() + "…"


def _line(text: str, limit: int) -> str:
    # Be more conservative about disclosure than link recognition. Mask entire
    # URL-like words, including malformed addresses with embedded credentials.
    if "<" in text and _HTTP.search(text):
        text = _TOKENS.sub(lambda token: " " if _HTTP.search(token[0]) else token[0], text)
    words = []
    for word in text.split():
        cleaned = "".join(
            ch for ch in word if not unicodedata.category(ch).startswith("C") or _continuation(ch)
        )
        if cleaned and not _HTTP.search(cleaned):
            words.append(cleaned)
    return truncate_preview(" ".join(words), limit)


def message_content(
    *,
    author: str,
    group_title: str | None,
    kind: str,
    text: str,
    is_reply: bool,
    mentions: Sequence[Mapping[str, Any]] = (),
) -> MessageContent:
    return MessageContent(
        author=_line(author, 80) or "Участник",
        group_title=(_line(group_title, 100) or "Группа") if group_title is not None else None,
        kind=kind,
        text=_line(text, 160),
        is_reply=is_reply,
        has_link=_has_link(text, mentions),
    )


def security_content(device_name: str, os: str | None) -> SecurityContent:
    # Headers can be chosen by an arbitrary client. Only use fixed labels.
    device = None
    if device_name in ("iPhone", "iPad"):
        device = device_name
    elif device_name in _BROWSERS:
        device = f"{device_name} на {os}" if os in _SYSTEMS else device_name
    return SecurityContent(device)


def call_display(caller: str, *, video: bool) -> dict[str, str]:
    return {
        "title": "Входящий видеозвонок" if video else "Входящий аудиозвонок",
        "body": _line(caller, 80) or "SimpleChat",
    }


def display_fields(content: Content) -> dict[str, str]:
    if isinstance(content, SecurityContent):
        prefix = f"{content.device}. " if content.device else ""
        return {
            "title": "Новый вход в SimpleChat",
            "body": prefix + "Если это не вы, проверьте устройства.",
        }
    if isinstance(content, MembershipContent):
        name = _line(content.name, 80)
        body = "Состав группы изменился"
        if name:
            body = (
                f"Новый участник — {name}"
                if content.action == "joined"
                else f"{name} больше не в группе"
            )
        return {"title": _line(content.group_title, 100) or "Группа", "body": body}

    labels = []
    if content.group_title:
        labels.append(content.author)
    if content.is_reply:
        labels.append("Ответ")
    if content.kind in _MEDIA:
        labels.append(_MEDIA[content.kind])
    if content.has_link:
        labels.append("Ссылка")
    text = content.text
    if not text and not (content.is_reply or content.has_link or content.kind in _MEDIA):
        text = "Новое сообщение"
    body = " — ".join(part for part in (" · ".join(labels), text) if part)
    return {"title": content.group_title or content.author, "body": body}

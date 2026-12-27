from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import Literal
from uuid import UUID

type ReadKind = Literal["text", "photo", "video", "file", "sticker"]
type MessageKind = ReadKind | Literal["voice"]

MAX_TEXT_LENGTH = 4096


class InvalidText(ValueError):
    """The supplied value cannot be stored as a text message."""


def normalize_line_endings(value: str) -> str:
    return value.replace("\r\n", "\n").replace("\r", "\n")


def normalize_text(value: str) -> str:
    text = normalize_line_endings(value)
    if not text.strip() or len(text) > MAX_TEXT_LENGTH or "\x00" in text:
        raise InvalidText
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise InvalidText from exc
    return text


EMOJIS = ("like", "heart", "laugh", "wow", "sad", "fire", "clap", "thanks")
MESSAGE_EVENTS = {"message.created", "message.edited", "message.deleted", "reaction.changed"}


@dataclass(frozen=True, slots=True)
class Mention:
    account_id: UUID
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class Reaction:
    emoji_id: str
    count: int
    mine: bool


def validate_mentions(
    text: str,
    mentions: tuple[Mention, ...],
    members: dict[UUID, str],
    *,
    prior_text: str = "",
    prior: tuple[Mention, ...] = (),
) -> None:
    """Offsets are Unicode code points in the normalized string, never UTF-16 indices."""
    last = 0
    # Each existing link can survive once, even after the name has changed
    # hands. Additional occurrences must match the current owner.
    original = Counter((prior_text[m.start : m.end], m.account_id) for m in prior)
    for mention in mentions:
        if not last <= mention.start < mention.end <= len(text):
            raise InvalidText
        label = text[mention.start : mention.end]
        key = (label, mention.account_id)
        if original[key]:
            original[key] -= 1
        elif (
            mention.account_id not in members
            or label.casefold() != "@" + members[mention.account_id].casefold()
        ):
            raise InvalidText
        last = mention.end


def caption(value: str) -> str:
    normalized = normalize_line_endings(value)
    if len(normalized) > 1024 or "\x00" in normalized:
        raise InvalidText
    return normalized if normalized.strip() else ""


def media_digest(
    chat_id: UUID, kind: str, asset: UUID | None, sticker: str | None, value: str
) -> bytes:
    key = asset.bytes if asset else (sticker or "").encode()
    return sha256(kind.encode() + b"\0" + chat_id.bytes + key + b"\0" + value.encode()).digest()


def submission_digest(
    chat_id: UUID, normalized_text: str, mentions: tuple[Mention, ...] = ()
) -> bytes:
    """The sender and client UUID form the key. Hash the original command, not the row."""
    digest = sha256(b"text\x00" + chat_id.bytes + normalized_text.encode("utf-8"))
    # Maintain compatibility with text submissions made before mentions existed.
    for mention in mentions:
        if not 0 <= mention.start < mention.end <= len(normalized_text):
            raise InvalidText
        digest.update(
            b"\x00" + mention.account_id.bytes + mention.start.to_bytes(4) + mention.end.to_bytes(4)
        )
    return digest.digest()


def reply_digest(content_digest: bytes, reply_to_message_id: UUID) -> bytes:
    """Bind the original command to its target, independent of later edits or deletion."""
    return sha256(b"reply\x00" + reply_to_message_id.bytes + content_digest).digest()


@dataclass(frozen=True, slots=True)
class TextMessage:
    message_id: UUID
    chat_id: UUID
    sender_id: UUID
    client_message_id: UUID
    text: str
    created_seq: int
    updated_seq: int
    content_version: int
    created_at: datetime
    mentions: tuple[Mention, ...] = ()
    edited_at: datetime | None = None
    deleted_at: datetime | None = None
    kind: MessageKind = "text"
    asset_id: UUID | None = None
    sticker_id: str | None = None
    reply_to_message_id: UUID | None = None
    forward_author: str | None = None
    origin_chat: UUID | None = None
    origin_message: UUID | None = None
    origin_title: str | None = None

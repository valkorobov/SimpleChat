from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from uuid import UUID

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


def submission_digest(chat_id: UUID, normalized_text: str) -> bytes:
    """The sender and client UUID form the key. Hash the original command, not the row."""
    return sha256(b"text\x00" + chat_id.bytes + normalized_text.encode("utf-8")).digest()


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

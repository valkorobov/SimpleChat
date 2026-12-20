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
    original = {prior_text[m.start : m.end].casefold(): m.account_id for m in prior}
    for mention in mentions:
        if not last <= mention.start < mention.end <= len(text):
            raise InvalidText
        label = text[mention.start : mention.end].casefold()
        preserved = original.get(label)
        if preserved is not None:
            if preserved != mention.account_id:
                raise InvalidText
        elif (
            mention.account_id not in members
            or label != "@" + members[mention.account_id].casefold()
        ):
            raise InvalidText
        last = mention.end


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

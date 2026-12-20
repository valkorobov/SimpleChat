from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

MAX_PAGE_SIZE = 100
MAX_EVENT_PAGE_SIZE = 200
PREVIEW_LENGTH = 160


@dataclass(frozen=True, slots=True)
class Preview:
    message_id: UUID
    sender_id: UUID
    text: str
    created_at: datetime
    created_seq: int
    unread_count: int


class PreviewLookup(Protocol):
    """The caller supplies authorized chat IDs and their read cursors in one snapshot."""

    async def has_message(self, chat_id: UUID, created_seq: int) -> bool: ...

    async def previews(
        self, account_id: UUID, positions: dict[UUID, int]
    ) -> dict[UUID, Preview]: ...


@dataclass(frozen=True, slots=True)
class SendMessage:
    account_id: UUID
    chat_id: UUID
    membership_id: UUID
    client_message_id: UUID
    text: str


@dataclass(frozen=True, slots=True)
class Author:
    account_id: UUID
    username: str
    display_name: str


@dataclass(frozen=True, slots=True)
class MessageView:
    message_id: UUID
    chat_id: UUID
    sender_id: UUID
    client_message_id: UUID | None
    text: str
    created_seq: int
    updated_seq: int
    content_version: int
    created_at: datetime
    author: Author | None = None


@dataclass(frozen=True, slots=True)
class SendResult:
    message: MessageView
    created: bool


@dataclass(frozen=True, slots=True)
class HistoryPage:
    membership_id: UUID
    snapshot_seq: int
    items: tuple[MessageView, ...]
    has_more: bool


@dataclass(frozen=True, slots=True)
class ChatEvent:
    seq: int
    kind: str
    entity_id: UUID


@dataclass(frozen=True, slots=True)
class EventPage:
    membership_id: UUID
    events: tuple[ChatEvent, ...]
    messages: tuple[MessageView, ...]
    next_after: int
    last_event_seq: int
    has_more: bool


class Messaging(Protocol):
    async def send(self, command: SendMessage) -> SendResult: ...

    async def history(
        self, account_id: UUID, chat_id: UUID, *, before: int | None, limit: int
    ) -> HistoryPage: ...

    async def events(
        self, account_id: UUID, chat_id: UUID, *, after: int, limit: int
    ) -> EventPage: ...

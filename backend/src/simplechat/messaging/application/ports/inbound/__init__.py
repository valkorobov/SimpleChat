from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from simplechat.messaging.domain import Mention, MessageKind, Reaction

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
    deleted_at: datetime | None = None


class PreviewLookup(Protocol):
    """The caller supplies authorized chat IDs and their read cursors in one snapshot."""

    async def has_message(self, chat_id: UUID, created_seq: int) -> bool: ...

    async def receipt_spans(
        self, chat_id: UUID, reader: UUID, after: int, through: int
    ) -> dict[UUID, list[tuple[int, int]]]: ...

    async def previews(
        self, account_id: UUID, positions: dict[UUID, int], *, include_unread: bool = True
    ) -> dict[UUID, Preview]: ...


@dataclass(frozen=True, slots=True)
class SendMessage:
    account_id: UUID
    chat_id: UUID
    membership_id: UUID
    client_message_id: UUID
    text: str
    mentions: tuple[Mention, ...] = ()
    kind: MessageKind = "text"
    asset_id: UUID | None = None
    sticker_id: str | None = None
    reply_to_message_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class ForwardMessage:
    account_id: UUID
    chat_id: UUID
    membership_id: UUID
    client_message_id: UUID
    source_chat_id: UUID
    source_membership_id: UUID
    source_message_id: UUID
    source_content_version: int


@dataclass(frozen=True, slots=True)
class ForwardAuthor:
    author_display_name: str


@dataclass(frozen=True, slots=True)
class ForwardOrigin:
    copy_id: UUID
    group_title: str
    chat_id: UUID
    membership_id: UUID
    message_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class Attachment:
    asset_id: UUID
    name: str
    mime: str
    size: int
    has_preview: bool
    width: int | None
    height: int | None
    duration: float | None
    voice: bool | None = None
    waveform: list[int] | None = None


@dataclass(frozen=True, slots=True)
class Author:
    account_id: UUID
    username: str
    display_name: str


@dataclass(frozen=True, slots=True)
class ReplyPreview:
    message_id: UUID
    created_seq: int
    updated_seq: int
    sender_id: UUID
    kind: MessageKind
    text: str
    author: Author | None


@dataclass(frozen=True, slots=True)
class DeletedReplyTarget:
    message_id: UUID
    created_seq: int
    updated_seq: int
    deleted_at: datetime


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
    mentions: tuple[Mention, ...] = ()
    reactions: tuple[Reaction, ...] = ()
    edited_at: datetime | None = None
    deleted_at: datetime | None = None
    can_edit: bool = False
    can_delete: bool = False
    kind: MessageKind = "text"
    attachment: Attachment | None = None
    forwarded_from: ForwardAuthor | None = None
    sticker_id: str | None = None
    reply_to: ReplyPreview | DeletedReplyTarget | None = None


class VersionConflict(Exception):
    def __init__(self, current: MessageView):
        self.current = current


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
class MessageContext:
    membership_id: UUID
    snapshot_seq: int
    items: tuple[MessageView, ...]
    has_before: bool
    has_after: bool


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
    async def forward(self, cmd: ForwardMessage) -> SendResult | None: ...
    async def origins(
        self, actor: UUID, chat: UUID, mid: UUID, copies: set[UUID]
    ) -> list[ForwardOrigin]: ...

    async def edit(
        self,
        actor: UUID,
        mid: UUID,
        identifier: UUID,
        version: int,
        text: str,
        mentions: tuple[Mention, ...],
        is_caption: bool = False,
    ) -> MessageView: ...
    async def delete(self, actor: UUID, mid: UUID, identifier: UUID) -> MessageView: ...
    async def react(
        self, actor: UUID, mid: UUID, identifier: UUID, emoji: str, on: bool
    ) -> MessageView: ...

    async def send(self, command: SendMessage) -> SendResult: ...

    async def history(
        self, account_id: UUID, chat_id: UUID, *, before: int | None, limit: int
    ) -> HistoryPage: ...

    async def context(
        self, account_id: UUID, chat_id: UUID, message_id: UUID
    ) -> MessageContext: ...

    async def events(
        self, account_id: UUID, chat_id: UUID, *, after: int, limit: int
    ) -> EventPage: ...

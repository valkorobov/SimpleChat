from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol
from uuid import UUID


@dataclass(frozen=True, slots=True)
class Access:
    membership_id: UUID
    last_event_seq: int


class ChatAccess(Protocol):
    """Operations participating in the calling use case's transaction."""

    async def authorize(
        self, account_id: UUID, chat_id: UUID, membership_id: UUID | None, *, write: bool
    ) -> Access: ...

    async def advance(self, chat_id: UUID) -> int: ...


@dataclass(frozen=True, slots=True)
class Peer:
    account_id: UUID
    username: str
    display_name: str


@dataclass(frozen=True, slots=True)
class LastMessage:
    message_id: UUID
    sender_id: UUID
    text: str
    created_at: datetime
    created_seq: int


@dataclass(frozen=True, slots=True)
class ChatItem:
    chat_id: UUID
    membership_id: UUID
    peer: Peer
    created_at: datetime
    last_event_seq: int
    last_read_seq: int
    last_message: LastMessage | None
    unread_count: int

    @property
    def sort_key(self) -> tuple[datetime, UUID]:
        stamp = self.last_message.created_at if self.last_message else self.created_at
        return stamp, self.chat_id


SystemEventKind = Literal[
    "registration", "login", "login_failed", "logout", "session_revoked", "refresh_reuse"
]


@dataclass(frozen=True, slots=True)
class SystemPreview:
    event_id: int
    event_kind: SystemEventKind
    created_at: datetime
    count: int
    unread_count: int


@dataclass(frozen=True, slots=True)
class ChatList:
    items: list[ChatItem]
    system: SystemPreview | None


@dataclass(frozen=True, slots=True)
class ReadState:
    membership_id: UUID
    last_read_seq: int
    unread_count: int
    last_event_seq: int


class ConversationActions(Protocol):
    async def mark_read(
        self, account_id: UUID, chat_id: UUID, membership_id: UUID, last_read_seq: int
    ) -> ReadState: ...

    async def open_direct(self, account_id: UUID, peer_id: UUID) -> ChatItem: ...

    async def list_chats(self, account_id: UUID) -> list[ChatItem]: ...

    async def chat_list(self, account_id: UUID) -> ChatList: ...

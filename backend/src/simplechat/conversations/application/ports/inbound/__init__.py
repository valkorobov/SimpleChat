from dataclasses import dataclass
from datetime import datetime
from typing import Literal, NamedTuple, Protocol
from uuid import UUID

from simplechat.conversations.domain import DirectEntry, ReadSpan, Role


@dataclass(frozen=True, slots=True)
class Access:
    membership_id: UUID
    last_event_seq: int
    role: Role = "member"
    group: bool = False
    blocked: bool = False
    last_read_seq: int = 0
    saved: bool = False


class ChatAccess(Protocol):
    """Operations participating in the calling use case's transaction."""

    async def change(self, chat_id: UUID) -> int: ...

    async def authorize(
        self, account_id: UUID, chat_id: UUID, membership_id: UUID | None, *, write: bool
    ) -> Access: ...

    async def readers(self, chat_id: UUID) -> set[UUID]: ...
    async def presence_peers(self, account_id: UUID) -> dict[UUID, UUID]: ...
    async def avatar_viewers(self, account_id: UUID) -> set[UUID]: ...
    async def roles(self, chat_id: UUID) -> dict[UUID, str]: ...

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
    author: Peer | None = None
    deleted_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ChatItem:
    chat_id: UUID
    membership_id: UUID
    peer: Peer | None
    created_at: datetime
    last_event_seq: int
    last_read_seq: int
    last_message: LastMessage | None
    unread_count: int

    title: str
    description: str | None
    members_count: int
    role: Role
    pinned_at: datetime | None
    archived: bool
    hidden: bool
    muted: bool
    blocked_by_me: bool
    blocked: bool
    avatar_id: UUID | None = None
    read_receipts: tuple[ReadSpan, ...] = ()
    saved: bool = False

    @property
    def sort_key(self) -> tuple[bool, datetime, UUID]:
        stamp = self.last_message.created_at if self.last_message else self.created_at
        return self.pinned_at is not None, self.pinned_at or stamp, self.chat_id


class SnapshotEntry(NamedTuple):
    """Fixed v2 column order. All metadata is required, even for a warm preview."""

    chat_id: UUID
    membership_id: UUID
    peer_id: UUID | None
    created_at: datetime
    last_event_seq: int
    last_read_seq: int
    title: str | None
    description: str | None
    members_count: int
    role: Role
    pinned_at: datetime | None
    archived: bool
    hidden: bool
    muted: bool
    blocked_by_me: bool
    blocked_by_peer: bool
    read_receipts: tuple[ReadSpan, ...]
    saved: bool


def chat_item(
    entry: DirectEntry | SnapshotEntry,
    peer: Peer | None,
    avatar_id: UUID | None,
    last_message: LastMessage | None,
    unread_count: int,
) -> ChatItem:
    """Build the same public card after Chat or Inbox resolves the optional fields."""
    return ChatItem(
        chat_id=entry.chat_id,
        membership_id=entry.membership_id,
        peer=peer,
        saved=entry.saved,
        title="Избранное" if entry.saved else peer.display_name if peer else entry.title or "",
        description=entry.description,
        members_count=entry.members_count,
        role=entry.role,
        pinned_at=entry.pinned_at,
        archived=entry.archived,
        hidden=entry.hidden,
        muted=entry.muted,
        blocked_by_me=entry.blocked_by_me,
        blocked=entry.blocked_by_me or entry.blocked_by_peer,
        created_at=entry.created_at,
        last_event_seq=entry.last_event_seq,
        last_read_seq=entry.last_read_seq,
        read_receipts=entry.read_receipts,
        avatar_id=avatar_id,
        last_message=last_message,
        unread_count=0 if entry.saved else unread_count,
    )


SystemEventKind = Literal[
    "approval_requested",
    "approval_granted",
    "approval_rejected",
    "emergency",
    "emergency_completed",
    "suspicious",
    "approval_changed",
    "factors_changed",
    "recovery_changed",
    "recovery_started",
    "recovery_waiting",
    "recovery_cancelled",
    "recovery_completed",
    "recovery_invite",
    "registration",
    "login",
    "login_failed",
    "logout",
    "session_revoked",
    "refresh_reuse",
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
    own_avatar_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class ChatSnapshot:
    """Unsorted rows from a single Chat read. Reused memberships require a local count."""

    account_id: UUID
    total: int
    items: list[ChatItem]
    own_avatar_id: UUID | None
    reuse: tuple[UUID, ...]


class SnapshotRow(NamedTuple):
    """A null count authorizes reuse. A null preview means the chat is empty."""

    entry: SnapshotEntry
    peer: Peer | None
    avatar_id: UUID | None
    unread_count: int | None
    last_message: LastMessage | None | Literal["reuse"]


@dataclass(frozen=True, slots=True)
class ChatSnapshotV2:
    version: Literal[2]
    account_id: UUID
    total: int
    items: list[SnapshotRow]
    own_avatar_id: UUID | None


@dataclass(frozen=True, slots=True)
class ReadState:
    membership_id: UUID
    last_read_seq: int
    unread_count: int
    last_event_seq: int


class ChatListReader(Protocol):
    async def chat_list(self, account_id: UUID) -> ChatList: ...


class ConversationActions(ChatListReader, Protocol):
    async def mark_read(
        self, account_id: UUID, chat_id: UUID, membership_id: UUID, last_read_seq: int
    ) -> ReadState: ...

    async def open_saved(self, account_id: UUID) -> tuple[ChatItem, bool]: ...

    async def open_direct(self, account_id: UUID, peer_id: UUID) -> ChatItem: ...

    async def list_chats(self, account_id: UUID) -> list[ChatItem]: ...

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Self
from uuid import UUID

type Role = Literal["owner", "admin", "member"]


@dataclass(frozen=True, slots=True)
class ReadSpan:
    """The sender's messages with after_seq < created_seq <= through_seq."""

    after_seq: int
    through_seq: int


@dataclass(frozen=True, slots=True)
class DirectPair:
    first: UUID
    second: UUID

    def __post_init__(self) -> None:
        if self.first >= self.second:
            raise ValueError("A direct chat requires two distinct, ordered accounts")

    @classmethod
    def between(cls, actor: UUID, peer: UUID) -> Self:
        return cls(min(actor, peer), max(actor, peer))


@dataclass(frozen=True, slots=True)
class DirectEntry:
    chat_id: UUID
    membership_id: UUID
    peer_id: UUID | None
    created_at: datetime
    last_event_seq: int
    last_read_seq: int
    title: str | None = None
    description: str | None = None
    members_count: int = 2
    role: Role = "member"
    pinned_at: datetime | None = None
    archived: bool = False
    hidden: bool = False
    muted: bool = False
    blocked_by_me: bool = False
    blocked_by_peer: bool = False
    read_receipts: tuple[ReadSpan, ...] = ()
    saved: bool = False

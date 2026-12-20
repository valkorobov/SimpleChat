from dataclasses import dataclass
from datetime import datetime
from typing import Self
from uuid import UUID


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
    peer_id: UUID
    created_at: datetime
    last_event_seq: int
    last_read_seq: int

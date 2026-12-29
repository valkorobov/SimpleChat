from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True, slots=True)
class ChatChange:
    chat_id: UUID
    seq: int

    def __post_init__(self) -> None:
        if not 0 < self.seq < 2**63:
            raise ValueError("Invalid change sequence")


@dataclass(frozen=True, slots=True)
class UserChange:
    account_id: UUID


@dataclass(frozen=True, slots=True)
class PresenceChange:
    """Recipient of an invalidation, never the subject of a presence change."""

    account_id: UUID


@dataclass(frozen=True, slots=True)
class CallChange:
    account_id: UUID
    group: bool = False


type Change = ChatChange | UserChange | PresenceChange | CallChange

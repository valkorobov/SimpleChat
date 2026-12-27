from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol
from uuid import UUID

from simplechat.conversations.domain import DirectEntry, DirectPair, Role


class Member(Protocol):
    id: UUID
    account_id: UUID
    role: Role
    pinned_at: datetime | None
    archived: bool
    hidden: bool
    muted: bool
    opened_at: datetime | None
    chat_id: UUID


class Invitation(Protocol):
    id: UUID
    chat_id: UUID
    inviter_id: UUID
    recipient_id: UUID
    expires_at: datetime
    resolved_at: datetime | None
    accepted_membership_id: UUID | None


class Groups(Protocol):
    """Tracked entities are persisted by the caller's transaction."""

    async def create(
        self, chat_id: UUID, title: str, description: str | None, now: datetime
    ) -> None: ...
    async def add(
        self, chat_id: UUID, account: UUID, mid: UUID, role: Role, read: int, now: datetime
    ) -> None: ...
    async def remove(self, member: Member, now: datetime) -> None: ...
    async def close(self, chat_id: UUID, now: datetime) -> None: ...
    async def entry(self, actor: UUID, chat_id: UUID) -> DirectEntry: ...
    async def rename(self, chat_id: UUID, title: str, description: str | None) -> None: ...
    async def members(self, chat_id: UUID) -> dict[UUID, Member]: ...
    async def lock(self, chat_id: UUID) -> None: ...
    async def flush(self) -> None: ...
    async def issue(
        self, invite_id: UUID, chat_id: UUID, actor: UUID, target: UUID, expires: datetime
    ) -> Invitation: ...
    async def invite(self, invite_id: UUID) -> Invitation | None: ...
    async def pending(
        self, now: datetime, *, chat: UUID | None = None, recipient: UUID | None = None
    ) -> list[tuple[Invitation, str]]: ...
    async def cancel(
        self,
        now: datetime,
        *,
        chat: UUID | None = None,
        inviter: UUID | None = None,
        pair: DirectPair | None = None,
    ) -> set[UUID]: ...
    async def lock_pair(self, pair: DirectPair) -> bool: ...
    async def block(self, actor: UUID, target: UUID, on: bool, now: datetime) -> None: ...
    async def blocks(self, actor: UUID) -> set[UUID]: ...
    async def advance(self, chat_id: UUID) -> int: ...


@dataclass(frozen=True)
class MembershipChange:
    action: Literal["joined", "removed"]
    subject_membership_id: UUID
    recipients: dict[UUID, UUID]  # account ID to its membership at the time of the change


class GroupChanges(Protocol):
    async def user_changed(self, account_id: UUID) -> None: ...
    async def append(
        self,
        chat_id: UUID,
        seq: int,
        kind: str,
        entity_id: UUID,
        *,
        membership: MembershipChange | None = None,
    ) -> None: ...

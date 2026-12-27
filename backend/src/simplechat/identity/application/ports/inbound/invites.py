"""Public views. An invitation secret only appears on IssuedInvite."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

InviteStatus = Literal["active", "expired", "exhausted", "revoked"]


@dataclass(frozen=True, slots=True)
class InvitePage[T]:
    items: list[T]
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class InviteAccess:
    role: Literal["admin", "delegate", "none"]
    issuance_enabled: bool
    policy_version: int
    quota: int | None
    used: int
    reserved: int
    available: int | None
    next_expiry: datetime | None


@dataclass(frozen=True, slots=True)
class InviteInfo:
    invite_id: UUID
    issuer_id: UUID
    issuer_username: str
    max_uses: int
    uses: int
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None
    status: InviteStatus


@dataclass(frozen=True, slots=True)
class InviteGrant:
    account_id: UUID
    username: str
    enabled: bool
    quota: int
    used: int
    reserved: int
    available: int
    version: int
    active_count: int


@dataclass(frozen=True, slots=True)
class InviteRedemption:
    account_id: UUID
    username: str
    redeemed_at: datetime


@dataclass(frozen=True, slots=True)
class InviteAuditEntry:
    created_at: datetime
    actor_id: UUID | None
    target_id: UUID | None
    actor_username: str | None
    target_username: str | None
    invite_id: UUID | None
    action: str
    details: dict[str, object]

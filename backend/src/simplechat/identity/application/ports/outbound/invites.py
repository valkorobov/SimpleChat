from datetime import datetime
from typing import Literal, Protocol
from uuid import UUID

from simplechat.identity.application.ports.inbound.invites import (
    InviteAuditEntry,
    InviteGrant,
    InviteInfo,
    InvitePage,
    InviteRedemption,
    InviteStatus,
)
from simplechat.identity.domain import Invitation
from simplechat.identity.domain.invites import Grant, IssuancePolicy, Reservation


class InviteChanges(Protocol):
    async def users_changed(self, account_ids: set[UUID]) -> None: ...


class InviteStore(Protocol):
    async def admin(self, account_id: UUID, *, lock: bool = False) -> bool | None: ...
    async def invite_policy(
        self, lock: Literal["read", "write"] | None = None
    ) -> IssuancePolicy: ...
    async def save_policy(self, policy: IssuancePolicy) -> None: ...
    async def invite_grant(self, uid: UUID, *, lock: bool = False) -> Grant | None: ...
    async def save_grant(self, grant: Grant, now: datetime) -> None: ...
    async def reservation(self, issuer_id: UUID | None, now: datetime) -> Reservation: ...
    async def issued(self, uid: UUID, request_id: UUID) -> bool: ...
    async def invitation(self, invite_id: UUID, *, lock: bool = False) -> Invitation | None: ...
    async def revoke_invites(
        self,
        issuer_id: UUID,
        now: datetime,
        invite_id: UUID | None = None,
    ) -> list[UUID]: ...
    async def invite_list(
        self,
        now: datetime,
        status: InviteStatus | None,
        issuer_id: UUID | None,
        request_id: UUID | None,
        cursor: str | None,
        limit: int,
    ) -> InvitePage[InviteInfo]: ...
    async def redemptions(
        self, invite_id: UUID, cursor: str | None, limit: int
    ) -> InvitePage[InviteRedemption]: ...
    async def grants(
        self,
        now: datetime,
        uid: UUID | None,
        cursor: str | None,
        limit: int,
    ) -> InvitePage[InviteGrant]: ...
    async def invite_audit(
        self,
        actor_id: UUID | None,
        target_id: UUID | None,
        action: str | None,
        cursor: str | None,
        limit: int,
    ) -> InvitePage[InviteAuditEntry]: ...
    async def audit_invite(
        self,
        now: datetime,
        actor_id: UUID,
        target_id: UUID | None,
        invite_id: UUID | None,
        action: str,
        details: dict[str, object],
    ) -> None: ...
    async def invite_recipients(self, *, delegates: bool = False) -> set[UUID]: ...

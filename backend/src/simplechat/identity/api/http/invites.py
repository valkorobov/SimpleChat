from collections.abc import Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field

from simplechat.identity.application.ports.inbound.invites import (
    InviteAccess,
    InviteAuditEntry,
    InviteGrant,
    InviteInfo,
    InvitePage,
    InviteRedemption,
    InviteStatus,
)
from simplechat.identity.application.use_cases import AccountService
from simplechat.identity.domain import MAX_INVITE_USES
from simplechat.identity.domain.sessions import Session

Limit = Annotated[int, Query(ge=1, le=100)]
Cursor = Annotated[str | None, Query(max_length=100)]


class InviteGrantUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool
    quota: int = Field(ge=0, le=MAX_INVITE_USES)
    expected_version: int = Field(ge=0, le=2**53 - 1)
    username: str | None = Field(default=None, max_length=33)


class InvitePolicyUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    issuance_enabled: bool
    expected_version: int = Field(ge=1, le=2**53 - 1)


def management_router(
    get_service: Callable[..., object],
    get_actor: Callable[..., object],
    passive: Callable[..., object],
) -> APIRouter:
    router = APIRouter(prefix="/invites", tags=["identity"])
    Service = Annotated[AccountService, Depends(get_service)]
    Reader = Annotated[Session, Depends(passive)]
    Actor = Annotated[UUID, Depends(get_actor)]

    @router.get("/access")
    async def invite_access(service: Service, session: Reader) -> InviteAccess:
        return await service.invites.access(session.account_id)

    @router.get("")
    async def list_invites(
        service: Service,
        session: Reader,
        status: InviteStatus | None = None,
        issuer_id: UUID | None = None,
        request_id: UUID | None = None,
        cursor: Cursor = None,
        limit: Limit = 30,
    ) -> InvitePage[InviteInfo]:
        return await service.invites.history(
            session.account_id, status, issuer_id, request_id, cursor, limit
        )

    @router.post("/{invite_id}/revoke")
    async def revoke_invite(service: Service, actor: Actor, invite_id: UUID) -> InviteInfo:
        return await service.invites.revoke(actor, invite_id)

    @router.get("/{invite_id}/redemptions")
    async def invite_redemptions(
        service: Service,
        session: Reader,
        invite_id: UUID,
        cursor: Cursor = None,
        limit: Limit = 30,
    ) -> InvitePage[InviteRedemption]:
        return await service.invites.redemptions(session.account_id, invite_id, cursor, limit)

    @router.get("/grants")
    async def invite_grants(
        service: Service,
        session: Reader,
        account_id: UUID | None = None,
        cursor: Cursor = None,
        limit: Limit = 30,
    ) -> InvitePage[InviteGrant]:
        return await service.invites.grants(session.account_id, account_id, cursor, limit)

    @router.put("/grants/{account_id}")
    async def set_invite_grant(
        service: Service,
        actor: Actor,
        account_id: UUID,
        body: InviteGrantUpdate,
    ) -> InviteGrant:
        return await service.invites.set_grant(
            actor, account_id, body.enabled, body.quota, body.expected_version, body.username
        )

    @router.put("/policy")
    async def set_invite_policy(
        service: Service, actor: Actor, body: InvitePolicyUpdate
    ) -> InviteAccess:
        return await service.invites.set_policy(actor, body.issuance_enabled, body.expected_version)

    @router.get("/audit")
    async def invite_audit(
        service: Service,
        session: Reader,
        actor_id: UUID | None = None,
        target_id: UUID | None = None,
        action: Annotated[str | None, Query(max_length=32)] = None,
        cursor: Cursor = None,
        limit: Limit = 30,
    ) -> InvitePage[InviteAuditEntry]:
        return await service.invites.audit(
            session.account_id, actor_id, target_id, action, cursor, limit
        )

    return router

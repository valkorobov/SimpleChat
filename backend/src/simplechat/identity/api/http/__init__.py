from collections.abc import Callable
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from simplechat.identity.application.ports.inbound import IssuedInvite, Profile, ProfileService
from simplechat.identity.domain import MAX_INVITE_DAYS, MAX_INVITE_USES


class InviteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    max_uses: int = Field(default=1, ge=1, le=MAX_INVITE_USES)
    ttl_days: int = Field(default=7, ge=1, le=MAX_INVITE_DAYS)


def make_router(get_service: Callable[..., object], get_actor: Callable[..., object]) -> APIRouter:
    router = APIRouter(tags=["identity"])

    @router.post("/invites", status_code=201)
    async def issue_invite(
        payload: InviteRequest,
        actor: UUID = Depends(get_actor),
        service: ProfileService = Depends(get_service),
    ) -> IssuedInvite:
        return await service.issue_invite(actor, payload.max_uses, payload.ttl_days)

    @router.get("/profiles/by-username/{username}")
    async def find_profile(
        username: str,
        _actor: UUID = Depends(get_actor),
        service: ProfileService = Depends(get_service),
    ) -> Profile:
        return await service.find_profile(username)

    @router.get("/me")
    async def me(
        actor: UUID = Depends(get_actor),
        service: ProfileService = Depends(get_service),
    ) -> Profile:
        return await service.me(actor)

    return router

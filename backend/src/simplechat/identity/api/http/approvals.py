from collections.abc import Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field

from simplechat.identity.api.http.sessions import (
    ClientHeader,
    IssuedSession,
    _check_transport,
    _issue,
)
from simplechat.identity.application.use_cases.approvals import ApprovalService
from simplechat.identity.domain.approvals import Approval, Queue, Review
from simplechat.identity.domain.factors import Options, Proof
from simplechat.identity.domain.sessions import Session


class RevokeRequest(BaseModel):
    target: UUID | None = None
    proof: Proof


class ReviewUpdate(BaseModel):
    id: UUID
    done: list[int] = Field(max_length=4)
    finish: bool = Field(default=False, strict=True)


class Initiator(BaseModel):
    secret: str = Field(max_length=128, repr=False)


def make_router(
    get_service: Callable[..., object], current: Callable[..., object], origin: str
) -> APIRouter:
    async def checked(request: Request, client: ClientHeader) -> None:
        _check_transport(request, origin, client)

    router = APIRouter(prefix="/approvals", tags=["approvals"], dependencies=[Depends(checked)])
    Service = Annotated[ApprovalService, Depends(get_service)]
    Actor = Annotated[Session, Depends(current)]

    @router.get("")
    async def approvals(actor: Actor, service: Service) -> Queue:
        return await service.queue(actor)

    @router.post("/revoke", status_code=204)
    async def confirmed_revoke(actor: Actor, service: Service, data: RevokeRequest) -> None:
        await service.revoke(actor, data.target, data.proof)

    @router.get("/review")
    async def review(actor: Actor, service: Service) -> Review | None:
        return await service.review(actor)

    @router.put("/review", status_code=204)
    async def update_review(actor: Actor, service: Service, data: ReviewUpdate) -> None:
        await service.save_review(actor, Review(data.id, data.done), data.finish)

    @router.post("/lift")
    async def lift(actor: Actor, service: Service) -> Approval:
        return await service.lift(actor)

    @router.post("/{rid}/options")
    async def device_options(rid: UUID, service: Service) -> Options:
        return await service.options(rid)

    @router.post("/{rid}/approve", status_code=204)
    async def approve(rid: UUID, proof: Proof, service: Service) -> None:
        await service.approve(rid, proof)

    @router.post("/{rid}/reject", status_code=204)
    async def reject(rid: UUID, actor: Actor, service: Service) -> None:
        await service.reject(rid, actor)

    @router.post("/{rid}/cancel", status_code=204)
    async def cancel(rid: UUID, data: Initiator, client: ClientHeader, service: Service) -> None:
        await service.cancel(rid, client, data.secret)

    @router.post("/{rid}/claim", response_model_exclude_none=True)
    async def claim(
        rid: UUID, data: Initiator, client: ClientHeader, service: Service, response: Response
    ) -> IssuedSession:
        pair = await service.claim(rid, client, data.secret)
        return _issue(response, client, pair, await service.factors.accounts.me(pair.account_id))

    return router

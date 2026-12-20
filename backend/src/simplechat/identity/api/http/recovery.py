import base64
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from simplechat.identity.application.use_cases.recovery import RecoveryService
from simplechat.identity.domain.factors import Options, Proof
from simplechat.identity.domain.recovery import (
    Issued,
    Method,
    Overview,
    Progress,
    Purpose,
    Setup,
    Started,
)
from simplechat.identity.domain.sessions import Session
from simplechat.shared.errors import AppError

from .sessions import ClientHeader, _check_transport


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ConfirmIdentity(Body):
    proof: Proof


class Invitation(ConfirmIdentity):
    account_id: UUID


class SavedBatch(Body):
    batch_id: UUID


class Start(Body):
    login: str = Field(max_length=128, repr=False)
    method: Method
    purpose: Purpose
    public_key: str = Field(max_length=44)


def decode(value: str, size: int) -> bytes:
    try:
        raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except ValueError:
        raise AppError("invalid_recovery") from None
    if len(raw) != size:
        raise AppError("invalid_recovery")
    return raw


class Envelope(Body):
    payload: str = Field(max_length=65536, repr=False)
    signature: str = Field(max_length=88, repr=False)

    def parse[T: Body](self, model: type[T]) -> T:
        try:
            return model.model_validate_json(self.payload)
        except ValidationError:
            raise AppError("invalid_recovery") from None


class Claim(Body):
    code: str | None = Field(default=None, max_length=64, repr=False)


class Finish(Body):
    session: str = Field(max_length=128, repr=False)
    saved: bool = Field(strict=True)
    password: str | None = Field(default=None, max_length=128, repr=False)
    totp: str | None = Field(default=None, max_length=12, repr=False)
    challenge_id: UUID | None = None
    credential: dict[str, Any] | None = Field(default=None, repr=False)


def make_router(
    get_recovery: Callable[..., object],
    current: Callable[..., object],
    web_origin: str,
    check_social: Callable[[str], Awaitable[None]],
) -> APIRouter:
    async def transport(request: Request, client: ClientHeader) -> None:
        _check_transport(request, web_origin, client)

    router = APIRouter(prefix="/recovery", tags=["recovery"], dependencies=[Depends(transport)])
    Service = Annotated[RecoveryService, Depends(get_recovery)]
    User = Annotated[Session, Depends(current)]

    @router.get("")
    async def recovery_overview(service: Service, user: User) -> Overview:
        return await service.overview(user)

    @router.post("/codes")
    async def issue_codes(body: ConfirmIdentity, service: Service, user: User) -> Issued:
        return await service.issue(user, body.proof)

    @router.post("/codes/confirm", status_code=204)
    async def save_codes(body: SavedBatch, service: Service, user: User) -> None:
        await service.confirm(user, body.batch_id)

    @router.post("/contacts", status_code=204)
    async def invite_contact(body: Invitation, service: Service, user: User) -> None:
        await service.contact(user, body.account_id, "invite", body.proof)

    @router.post("/contacts/{account_id}/{decision}", status_code=204)
    async def change_contact(
        account_id: UUID,
        decision: Literal["accept", "decline", "remove"],
        body: ConfirmIdentity,
        service: Service,
        user: User,
    ) -> None:
        await service.contact(user, account_id, decision, body.proof)

    @router.post("/requests/{request_id}/cancel", status_code=204)
    async def reject_request(request_id: UUID, service: Service, user: User) -> None:
        await service.owner_cancel(user, request_id)

    @router.post("/requests/{request_id}/{vote}", status_code=204)
    async def recovery_vote(
        request_id: UUID,
        vote: Literal["approve", "withdraw"],
        body: ConfirmIdentity,
        service: Service,
        user: User,
    ) -> None:
        await service.vote(user, request_id, vote == "approve", body.proof)

    @router.post("/start")
    async def start_recovery(body: Start, service: Service, request: Request) -> Started:
        if body.method == "contacts":
            await check_social(request.client.host if request.client else "")
        return await service.start(
            body.login, body.method, body.purpose, decode(body.public_key, 32)
        )

    @router.post("/{request_id}/device-options")
    async def device_options(request_id: UUID, service: Service) -> Options:
        return await service.device_options(request_id)

    @router.post("/{request_id}/device", status_code=204)
    async def approve_recovery(request_id: UUID, body: Proof, service: Service) -> None:
        await service.device(request_id, body)

    @router.post("/{request_id}/status")
    async def recovery_status(request_id: UUID, body: Envelope, service: Service) -> Progress:
        return await service.status(request_id, body.payload, decode(body.signature, 64))

    @router.post("/{request_id}/cancel", status_code=204)
    async def cancel_recovery(request_id: UUID, body: Envelope, service: Service) -> None:
        await service.cancel(request_id, body.payload, decode(body.signature, 64))

    @router.post("/{request_id}/claim")
    async def claim_recovery(request_id: UUID, body: Envelope, service: Service) -> Setup:
        return await service.claim(
            request_id, body.payload, decode(body.signature, 64), body.parse(Claim).code
        )

    @router.post("/{request_id}/finish", status_code=204)
    async def finish_recovery(request_id: UUID, body: Envelope, service: Service) -> None:
        data = body.parse(Finish)
        proof = Proof(data.password, data.totp, data.challenge_id, data.credential)
        await service.finish(
            request_id, body.payload, decode(body.signature, 64), data.session, data.saved, proof
        )

    return router

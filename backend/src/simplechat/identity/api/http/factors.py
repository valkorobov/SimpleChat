from collections.abc import Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, ConfigDict, Field

from simplechat.identity.api.http.sessions import IssuedSession, _issue
from simplechat.identity.application.use_cases.factors import FactorService, Status
from simplechat.identity.domain.approvals import Pending
from simplechat.identity.domain.factors import Options, Proof
from simplechat.identity.domain.sessions import Client, DeviceInfo, Session


class Intent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str = Field(max_length=48)
    target: UUID | None = None


class Change(Intent):
    proof: Proof = Field(repr=False)
    name: str | None = Field(default=None, max_length=80)
    new_password: str | None = Field(default=None, max_length=128, repr=False)
    code: str | None = Field(default=None, max_length=6, repr=False)


class Changed(BaseModel):
    session: IssuedSession | None = None
    options: Options | None = None
    secret: str | None = Field(default=None, repr=False)
    challenge_id: UUID | None = None


def make_router(
    get_factors: Callable[..., object],
    current: Callable[..., object],
    checked_client: Callable[..., object],
    device_info: Callable[..., object],
) -> APIRouter:
    router = APIRouter(tags=["factors"])
    Factors = Annotated[FactorService, Depends(get_factors)]
    Actor = Annotated[Session, Depends(current)]

    @router.post("/passkeys/options")
    async def options(service: Factors, client: Client = Depends(checked_client)) -> Options:
        return await service.login_options()

    @router.post("/passkeys/login", response_model_exclude_none=True)
    async def login(
        data: Proof,
        response: Response,
        service: Factors,
        client: Client = Depends(checked_client),
        device: DeviceInfo = Depends(device_info),
    ) -> IssuedSession | Pending:
        pair = await service.key_login(data, client, device)
        if isinstance(pair, Pending):
            return pair
        return _issue(response, client, pair, await service.accounts.me(pair.account_id))

    @router.get("/factors")
    async def status(session: Actor, service: Factors) -> Status:
        return await service.status(session)

    @router.post("/factors/options")
    async def confirm(data: Intent, session: Actor, service: Factors) -> Options:
        return await service.confirm_options(session, data.action, data.target)

    @router.post("/factors/change", response_model_exclude_none=True)
    async def change(data: Change, session: Actor, response: Response, service: Factors) -> Changed:
        result = await service.change(
            session, data.action, data.target, data.proof, data.name, data.new_password, data.code
        )
        tokens = None
        if result.pair:
            tokens = _issue(
                response, session.client, result.pair, await service.accounts.me(session.account_id)
            )
        return Changed(
            session=tokens,
            options=result.options,
            secret=result.secret,
            challenge_id=result.challenge_id,
        )

    return router

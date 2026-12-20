"""Wire the public Realtime endpoints and the private checks on their owners."""

import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Body, Depends, FastAPI
from pydantic import BaseModel, Field, TypeAdapter, ValidationError
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from simplechat.bootstrap.maintenance import _expire_presence
from simplechat.bootstrap.services import Services
from simplechat.bootstrap.transport import Database, Event, consume, post
from simplechat.identity.domain.sessions import Session
from simplechat.shared.errors import AppError
from simplechat.shared.runtime import SystemClock
from simplechat.sync.api.http import make_router, presence_router
from simplechat.sync.application.ports.outbound import Grant, ResyncRequired
from simplechat.sync.application.use_cases.presence import PresenceService
from simplechat.sync.domain import ChatChange, UserChange
from simplechat.sync.infrastructure.integrations import BatchedAccess
from simplechat.sync.infrastructure.persistence.redis_presence import RedisPresence
from simplechat.sync.infrastructure.redis_runtime import RedisRuntime

PREFIX = "/internal/realtime"
_grant = TypeAdapter(Grant)
_active = TypeAdapter(set[tuple[UUID, UUID, int]])
_readers = TypeAdapter(set[UUID])
_peers = TypeAdapter(dict[UUID, UUID])


class Ticket(BaseModel):
    ticket: str = Field(min_length=1, max_length=1024, repr=False)
    client: Literal["ios", "web"]


def identity_router(graph: Callable[..., object]) -> APIRouter:
    router = APIRouter(prefix=PREFIX)

    @router.post("/consume")
    async def consume_ticket(data: Ticket, services: Services = Depends(graph)) -> Grant:
        session = await services.sessions.consume(data.ticket, data.client)
        return Grant(session.account_id, session.session_id, session.generation)

    @router.post("/active")
    async def active(
        ids: set[UUID] = Body(embed=True), services: Services = Depends(graph)
    ) -> set[tuple[UUID, UUID, int]]:
        return await services.sessions.active_batch(ids)

    return router


def chat_router(graph: Callable[..., object]) -> APIRouter:
    router = APIRouter(prefix=PREFIX)

    @router.post("/readers")
    async def readers(
        chat_id: UUID = Body(embed=True), services: Services = Depends(graph)
    ) -> set[UUID]:
        async with services.uow.transaction(snapshot=True):
            return await services.conversations.readers(chat_id)

    @router.post("/peers")
    async def peers(
        account_id: UUID = Body(embed=True), services: Services = Depends(graph)
    ) -> dict[UUID, UUID]:
        async with services.uow.transaction(snapshot=True):
            return await services.conversations.presence_peers(account_id)

    return router


class RemoteAccess(BatchedAccess):
    async def consume(self, ticket: str, web: bool) -> Grant:
        try:
            data = await post(
                "identity",
                PREFIX + "/consume",
                {"ticket": ticket, "client": "web" if web else "ios"},
            )
            return _grant.validate_python(data)
        except AppError as error:
            if error.status == 401:
                raise
            raise ResyncRequired from None
        except ValidationError:
            raise ResyncRequired from None

    async def _valid(self, session_ids: set[UUID]) -> set[tuple[UUID, UUID, int]]:
        data = await post("identity", PREFIX + "/active", {"ids": session_ids})
        return _active.validate_python(data)

    async def _readers(self, chat_id: UUID) -> set[UUID]:
        data = await post("chat", PREFIX + "/readers", {"chat_id": chat_id})
        return _readers.validate_python(data)

    async def presence_peers(self, account_id: UUID) -> dict[UUID, UUID]:
        data = await post("chat", PREFIX + "/peers", {"account_id": account_id})
        return _peers.validate_python(data)


class IndependentWrites:
    """Lease transitions run atomically in Redis. Each durable visit owns its SQL commit."""

    def transaction(self, *, snapshot: bool = False) -> AbstractAsyncContextManager[None]:
        return nullcontext()


async def forward(runtime: RedisRuntime, event: Event) -> None:
    # Retries may repeat a hint. Clients advance only after an authorized HTTP page.
    if event.topic == "chat.events.v1" and event.kind == "chat.changed":
        seq = event.payload.get("seq")
        if type(seq) is not int or not 1 <= seq < 2**63:
            raise ValueError("Invalid chat sequence")
        await runtime.publish(ChatChange(event.key, seq))
    elif event.kind in ("user.changed", "session.revoked"):
        await runtime.publish(UserChange(event.key))


def install(
    app: FastAPI, database: Database, passive: Callable[..., Awaitable[Session]], web_origin: str
) -> AbstractAsyncContextManager[None]:
    redis = Redis.from_url(
        os.environ["SIMPLECHAT_REDIS_URL"],
        socket_timeout=3,
        socket_connect_timeout=2,
        decode_responses=True,
        retry=Retry(NoBackoff(), 0),
    )
    runtime = RedisRuntime(redis)
    access = RemoteAccess()
    presence = PresenceService(
        IndependentWrites(), RedisPresence(redis, database), access, runtime, SystemClock()
    )

    async def actor(session: Session = Depends(passive)) -> UUID:
        return session.account_id

    @asynccontextmanager
    async def scope() -> AsyncIterator[PresenceService]:
        try:
            yield presence
        except (AppError, ValidationError, RedisError, SQLAlchemyError, OSError):
            raise ResyncRequired from None

    async def get_presence() -> AsyncIterator[PresenceService]:
        try:
            yield presence
        except (ValidationError, RedisError, SQLAlchemyError, OSError):
            raise AppError("presence_unavailable", 503) from None

    app.include_router(presence_router(get_presence, actor), prefix="/v1")
    app.include_router(make_router(runtime, access, web_origin, scope), prefix="/v1")

    async def publish(event: Event) -> None:
        await forward(runtime, event)

    @asynccontextmanager
    async def lifespan() -> AsyncIterator[None]:
        try:
            await runtime.start()
            async with asyncio.TaskGroup() as tasks:
                cleanup = tasks.create_task(_expire_presence(scope))
                relay = tasks.create_task(
                    consume("realtime.v1", ["chat.events.v1", "identity.events.v1"], publish)
                )
                try:
                    yield
                finally:
                    cleanup.cancel()
                    relay.cancel()
        finally:
            await runtime.stop()
            await redis.aclose()

    return lifespan()

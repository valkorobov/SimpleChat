"""Wire the public Realtime endpoints and the private checks on their owners."""

import asyncio
import os
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from time import monotonic
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Body, Depends, FastAPI
from pydantic import BaseModel, Field, TypeAdapter, ValidationError
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from simplechat.bootstrap.services import Services
from simplechat.bootstrap.transport import Event, consume, post
from simplechat.shared import telemetry
from simplechat.shared.errors import AppError
from simplechat.shared.runtime import SystemClock
from simplechat.sync.api.http import make_router
from simplechat.sync.application.ports.outbound import Grant, ResyncRequired
from simplechat.sync.application.use_cases.typing import TypingRelay
from simplechat.sync.domain import ChatChange, UserChange
from simplechat.sync.infrastructure.integrations import BatchedAccess
from simplechat.sync.infrastructure.redis_runtime import RedisRuntime

PREFIX = "/internal/realtime"
_grant = TypeAdapter(Grant)
_active = TypeAdapter(set[tuple[UUID, UUID, int]])
_ids = TypeAdapter(set[UUID])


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

    @router.post("/typing-peer")
    async def typing_peer(
        account_id: UUID = Body(),
        chat_id: UUID = Body(),
        membership_id: UUID = Body(),
        services: Services = Depends(graph),
    ) -> UUID | None:
        async with services.uow.transaction(snapshot=True):
            return await services.conversations.typing_peer(account_id, chat_id, membership_id)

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
        return _ids.validate_python(data)


async def typing_peer(account: UUID, chat: UUID, membership: UUID) -> UUID | None:
    started = monotonic()
    try:
        data = await post(
            "chat",
            PREFIX + "/typing-peer",
            {"account_id": account, "chat_id": chat, "membership_id": membership},
        )
        return UUID(data) if isinstance(data, str) else None
    except ValueError:
        return None
    finally:
        telemetry.metrics.typing_check.record(monotonic() - started)


class RemotePresence:
    """Bound the queue in front of the separate HTTP pool. Drop work on overload."""

    def __init__(self) -> None:
        self._active = 0

    async def _request(self, method: str, body: dict[str, object]) -> object:
        if self._active >= 512:
            telemetry.metrics.failures.add(
                1, {"component": "presence.queue", "error.type": "QueueFull"}
            )
            return None
        self._active += 1
        try:
            async with asyncio.timeout(2):
                return await post("presence", "/internal/presence/" + method, body)
        except AppError:
            return None
        except (TimeoutError, OSError) as exc:
            telemetry.failure("presence." + method, exc)
            return None
        finally:
            self._active -= 1

    async def connect(self, account: UUID, connection: UUID) -> bool:
        result = await self._request(
            "connect",
            {
                "account_id": account,
                "connection_id": connection,
                "confirmed_at": SystemClock().now(),
            },
        )
        return result is True

    async def renew(self, connections: set[UUID]) -> set[UUID]:
        result = await self._request("renew", {"ids": connections})
        if not isinstance(result, list):
            return set()
        try:
            return _ids.validate_python(result) & connections
        except ValidationError:
            return set()

    async def disconnect(self, connection: UUID, *, lost: bool) -> None:
        await self._request("disconnect", {"connection_id": connection, "lost": lost})


async def forward(runtime: RedisRuntime, event: Event) -> None:
    # Retries may repeat a hint. Clients advance only after an authorized HTTP page.
    if event.topic == "chat.events.v1" and event.kind == "chat.changed":
        seq = event.payload.get("seq")
        if type(seq) is not int or not 1 <= seq < 2**63:
            raise ValueError("Invalid chat sequence")
        await runtime.publish(ChatChange(event.key, seq))
    elif event.topic == "identity.events.v1" and event.kind == "profile.changed":
        # Version one belongs to registration. This private signal carries no
        # username, history, profile data or chat identifiers to the socket.
        version = event.payload.get("profile_version")
        if type(version) is int and version > 1:
            await runtime.publish(UserChange(event.key))
    elif event.kind in ("user.changed", "session.revoked"):
        await runtime.publish(UserChange(event.key))


def install(
    app: FastAPI,
    web_origin: str,
    redis_url: str,
    *,
    calls: Callable[[UUID], bool] | None = None,
    video: Callable[[UUID], bool] | None = None,
) -> AbstractAsyncContextManager[None]:
    redis = Redis.from_url(
        redis_url,
        socket_timeout=3,
        socket_connect_timeout=2,
        decode_responses=True,
        retry=Retry(NoBackoff(), 0),
    )
    runtime = RedisRuntime(redis)
    access = RemoteAccess()
    typing = None
    if os.getenv("SIMPLECHAT_TYPING") == "1":
        typing = TypingRelay(
            access,
            typing_peer,
            runtime.publish_typing,
            lambda result: telemetry.metrics.typing.add(1, {"result": result}),
        )
        runtime.on_typing = typing.dispatch
    app.state.redis = redis
    app.state.runtime = runtime
    app.include_router(
        make_router(
            runtime, access, web_origin, RemotePresence(), calls=calls, video=video, typing=typing
        ),
        prefix="/v1",
    )

    async def publish(event: Event) -> None:
        await forward(runtime, event)

    @asynccontextmanager
    async def lifespan() -> AsyncIterator[None]:
        try:
            await runtime.start()
            async with asyncio.TaskGroup() as tasks:
                relay = tasks.create_task(
                    consume("realtime.v1", ["chat.events.v1", "identity.events.v1"], publish)
                )
                try:
                    yield
                finally:
                    relay.cancel()
        finally:
            await runtime.stop()
            await redis.aclose()

    return lifespan()

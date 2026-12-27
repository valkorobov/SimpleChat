"""Own the visit database, Redis leases and authorized presence snapshots."""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from uuid import UUID

from fastapi import Depends, FastAPI
from pydantic import TypeAdapter, ValidationError
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from simplechat.bootstrap import transport
from simplechat.identity.domain.sessions import Session
from simplechat.presence.api.http import internal_router, presence_router
from simplechat.presence.application.use_cases import PresenceService
from simplechat.presence.infrastructure.redis_presence import RedisPresence
from simplechat.presence.infrastructure.signals import RedisSignals
from simplechat.shared.errors import AppError
from simplechat.shared.runtime import SystemClock
from simplechat.sync.infrastructure.notifications import CHANNEL

logger = logging.getLogger(__name__)
_peers = TypeAdapter(dict[UUID, UUID])
_FAILURES = (ValidationError, RedisError, SQLAlchemyError, OSError, TimeoutError)


class RemoteContacts:
    async def presence_peers(self, account_id: UUID) -> dict[UUID, UUID]:
        data = await transport.post("chat", "/internal/realtime/peers", {"account_id": account_id})
        return _peers.validate_python(data)


async def _expire_presence(service: PresenceService) -> None:
    while True:
        try:
            if await service.expire():
                continue
        except (AppError, *_FAILURES):
            logger.warning("Presence cleanup unavailable, retrying on next interval")
        await asyncio.sleep(5)


def install(
    app: FastAPI,
    database: transport.Database,
    passive: Callable[..., Awaitable[Session]],
    redis_url: str,
) -> AbstractAsyncContextManager[None]:
    redis = Redis.from_url(
        redis_url,
        socket_timeout=3,
        socket_connect_timeout=2,
        decode_responses=True,
        retry=Retry(NoBackoff(), 0),
    )
    app.state.redis = redis
    service = PresenceService(
        RedisPresence(redis, database),
        RemoteContacts(),
        RedisSignals(redis, CHANNEL),
        SystemClock(),
    )

    async def actor(session: Session = Depends(passive)) -> UUID:
        return session.account_id

    async def get_presence() -> AsyncIterator[PresenceService]:
        try:
            yield service
        except _FAILURES:
            raise AppError("presence_unavailable", 503) from None

    app.include_router(presence_router(get_presence, actor), prefix="/v1")
    app.include_router(
        internal_router(get_presence),
        dependencies=[Depends(transport.internal_auth)],
        include_in_schema=False,
    )

    @asynccontextmanager
    async def lifespan() -> AsyncIterator[None]:
        try:
            async with asyncio.TaskGroup() as tasks:
                cleanup = tasks.create_task(_expire_presence(service))
                try:
                    yield
                finally:
                    cleanup.cancel()
        finally:
            await redis.aclose()

    return lifespan()

"""Identity and Chat RPCs consumed by Go Realtime and Presence."""

import asyncio
import os
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic_ns
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Body, Depends
from pydantic import BaseModel, Field
from sqlalchemy import event
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

from simplechat.bootstrap.services import Services
from simplechat.shared.errors import AppError

PREFIX = "/internal/realtime"


@dataclass(frozen=True, slots=True)
class Grant:
    account_id: UUID
    session_id: UUID
    generation: int


class Ticket(BaseModel):
    ticket: str = Field(min_length=1, max_length=1024, repr=False)
    client: Literal["ios", "web"]


def identity_router(graph: Callable[..., object], stats: dict[str, int] | None = None) -> APIRouter:
    router = APIRouter(prefix=PREFIX)

    @router.post("/consume")
    async def consume_ticket(data: Ticket, services: Services = Depends(graph)) -> Grant:
        if stats is not None:
            stats["consume"] += 1
            started = monotonic_ns()
        try:
            session = await services.sessions.consume(data.ticket, data.client)
            if stats is not None:
                stats["consume_results"] += 1
            return Grant(session.account_id, session.session_id, session.generation)
        except (Exception, asyncio.CancelledError):
            if stats is not None:
                stats["consume_failures"] += 1
            raise
        finally:
            if stats is not None:
                stats["consume_rpc_us"] += (monotonic_ns() - started) // 1000

    return router


def chat_router(graph: Callable[..., object], engine: AsyncEngine | None = None) -> APIRouter:
    router = APIRouter()
    measured = os.getenv("SIMPLECHAT_CHAT_ACCESS_STATS") == "1"
    if measured:
        # Per-process totals on a disposable single-worker Chat. Never retain identifiers.
        stats = {
            name + suffix: 0
            for name in ("readers", "peers", "typing_peer")
            for suffix in ("", "_results", "_failures", "_pool_us", "_sql_us", "_rpc_us")
        }
        pending: ContextVar[tuple[str, int] | None] = ContextVar("access_checkout", default=None)

        def checkout(*_: object) -> None:
            if request := pending.get():
                method, started = request
                stats[method + "_pool_us"] += (monotonic_ns() - started) // 1000
                pending.set(None)

        if engine is not None:
            event.listen(engine.sync_engine, "checkout", checkout)

        @router.get("/internal/access-stats")
        async def access_stats() -> dict[str, int]:
            return stats.copy()

    async def read[T](method: str, services: Services, operation: Callable[[], Awaitable[T]]) -> T:
        if measured:
            started = monotonic_ns()
            stats[method] += 1
            token = pending.set((method, started))
        try:
            async with services.uow.transaction(snapshot=True):
                if measured:
                    query = monotonic_ns()
                try:
                    result = await operation()
                finally:
                    if measured:
                        stats[method + "_sql_us"] += (monotonic_ns() - query) // 1000
            if measured:
                stats[method + "_results"] += (
                    len(result) if isinstance(result, (set, dict)) else int(result is not None)
                )
            return result
        except (Exception, asyncio.CancelledError) as exc:
            if measured:
                stats[method + "_failures"] += 1
            if isinstance(exc, SQLAlchemyError):
                raise AppError("service_unavailable", 503) from exc
            raise
        finally:
            if measured:
                pending.reset(token)
                stats[method + "_rpc_us"] += (monotonic_ns() - started) // 1000

    @router.post(PREFIX + "/readers")
    async def readers(
        chat_id: UUID = Body(embed=True), services: Services = Depends(graph)
    ) -> set[UUID]:
        return await read("readers", services, lambda: services.conversations.readers(chat_id))

    @router.post(PREFIX + "/typing-peer")
    async def typing_peer(
        account_id: UUID = Body(),
        chat_id: UUID = Body(),
        membership_id: UUID = Body(),
        services: Services = Depends(graph),
    ) -> UUID | None:
        return await read(
            "typing_peer",
            services,
            lambda: services.conversations.typing_peer(account_id, chat_id, membership_id),
        )

    @router.post(PREFIX + "/peers")
    async def peers(
        account_id: UUID = Body(embed=True), services: Services = Depends(graph)
    ) -> dict[UUID, UUID]:
        return await read(
            "peers", services, lambda: services.conversations.presence_peers(account_id)
        )

    return router

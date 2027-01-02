"""Identity and Chat RPCs consumed by Go Realtime and Presence."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic_ns
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Body, Depends
from pydantic import BaseModel, Field

from simplechat.bootstrap.services import Services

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

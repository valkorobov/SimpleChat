"""Authenticated Inbox reads and the private Chat snapshot contract."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from uuid import UUID

from asyncpg import PostgresError
from fastapi import APIRouter, Depends
from pydantic import BaseModel, TypeAdapter, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from simplechat.bootstrap import transport
from simplechat.bootstrap.directory import RemoteSecurity
from simplechat.bootstrap.services import Services
from simplechat.conversations.api.http import add_list_route
from simplechat.conversations.application.ports.inbound import ChatList, ChatSnapshot
from simplechat.conversations.application.ports.outbound import SystemPreviewReader
from simplechat.conversations.infrastructure.integrations import SecurityPreviewAdapter
from simplechat.inbox.application import Cache, Count, Counts, InvalidSnapshot, resolve_counts
from simplechat.inbox.infrastructure.cache import SqlCache
from simplechat.shared import telemetry
from simplechat.shared.errors import AppError

PATH = "/internal/inbox/snapshot"
_CACHE_FAILURES = (SQLAlchemyError, PostgresError, OSError, TimeoutError)
_CACHE_TIMEOUT = 0.25
_snapshot = TypeAdapter(ChatSnapshot)


class SnapshotRequest(BaseModel):
    account_id: UUID
    known: dict[UUID, tuple[UUID, int, int]]


def chat_router(graph: Callable[..., object]) -> APIRouter:
    api = APIRouter()

    @api.post(PATH)
    async def snapshot(
        request: SnapshotRequest, services: Services = Depends(graph)
    ) -> ChatSnapshot:
        return await services.conversations.snapshot(request.account_id, request.known)

    return api


async def _fetch(account_id: UUID, known: Counts) -> tuple[ChatSnapshot, Counts]:
    request = SnapshotRequest(
        account_id=account_id,
        known={mid: count.version for mid, count in known.items()},
    )
    raw = await transport.post("chat", PATH, request.model_dump(mode="json"))
    page = _snapshot.validate_python(raw)
    counts = resolve_counts(
        account_id,
        known,
        owner=page.account_id,
        total=page.total,
        rows=[
            Count(
                item.chat_id,
                item.membership_id,
                item.last_event_seq,
                item.last_read_seq,
                item.unread_count,
            )
            for item in page.items
        ],
        reuse=page.reuse,
    )
    return page, counts


@dataclass(slots=True)
class InboxService:
    cache: Cache
    security: SystemPreviewReader

    async def chat_list(self, account_id: UUID) -> ChatList:
        system = await self.security.preview(account_id)
        try:
            async with asyncio.timeout(_CACHE_TIMEOUT):
                previous: Counts | None = await self.cache.read(account_id)
        except _CACHE_FAILURES as exc:
            telemetry.failure("inbox.read", exc)
            previous = None

        # A partial list looks like an expulsion. Retry only the private snapshot,
        # without resolving the session or recording user activity again.
        try:
            page, counts = await _fetch(account_id, previous or {})
        except (ValidationError, InvalidSnapshot):
            try:
                page, counts = await _fetch(account_id, {})
            except (ValidationError, InvalidSnapshot):
                raise AppError("service_unavailable", 503) from None

        if previous is not None:
            try:
                async with asyncio.timeout(_CACHE_TIMEOUT):
                    await self.cache.update(account_id, previous, counts)
            except _CACHE_FAILURES as exc:
                telemetry.failure("inbox.write", exc)

        # A reused count is represented by zero on the wire. Leave the
        # immutable chat row untouched if zero is also the confirmed value.
        reused = {mid for mid in page.reuse if counts[mid].unread_count}
        items = [
            replace(item, unread_count=counts[item.membership_id].unread_count)
            if item.membership_id in reused
            else item
            for item in page.items
        ]
        items.sort(key=lambda item: item.sort_key, reverse=True)
        return ChatList(items, system, page.own_avatar_id)


def router(database: transport.Database, actor: Callable[..., object]) -> APIRouter:
    api = APIRouter(prefix="/chats", tags=["chats"])
    reader = InboxService(SqlCache(database), SecurityPreviewAdapter(RemoteSecurity()))

    async def service() -> InboxService:
        return reader

    add_list_route(api, service, actor)
    return api


@asynccontextmanager
async def running(database: transport.Database) -> AsyncIterator[None]:
    cache = SqlCache(database)

    async def maintain() -> None:
        while True:
            try:
                await cache.prune()
            except _CACHE_FAILURES as exc:
                telemetry.failure("inbox.cleanup", exc)
            await asyncio.sleep(60)

    async with asyncio.TaskGroup() as group:
        job = group.create_task(maintain())
        try:
            yield
        finally:
            job.cancel()

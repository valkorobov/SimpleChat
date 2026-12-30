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

from simplechat.bootstrap import inbox_metrics, transport
from simplechat.bootstrap.directory import InboxSessions, RemoteSecurity
from simplechat.bootstrap.services import Services
from simplechat.conversations.api.http import add_list_route
from simplechat.conversations.application.ports.inbound import (
    ChatList,
    ChatSnapshot,
    ChatSnapshotV2,
)
from simplechat.conversations.application.ports.outbound import SystemPreviewReader
from simplechat.conversations.infrastructure.integrations import SecurityPreviewAdapter
from simplechat.inbox.application import Cache, Count, Counts, InvalidSnapshot, resolve_counts
from simplechat.inbox.infrastructure.cache import SqlCache
from simplechat.inbox.infrastructure.integrations import (
    PreviewCache,
    resolve_snapshot,
    validate_card,
)
from simplechat.shared import telemetry
from simplechat.shared.errors import AppError

PATH = "/internal/inbox/snapshot"
PATH_V2 = "/internal/inbox/snapshot-v2"
_CACHE_FAILURES = (SQLAlchemyError, PostgresError, OSError, TimeoutError)
_CACHE_TIMEOUT = 0.25
_snapshot = TypeAdapter(ChatSnapshot)
_snapshot_v2 = TypeAdapter(ChatSnapshotV2)


class SnapshotRequest(BaseModel):
    account_id: UUID
    known: dict[UUID, tuple[UUID, int, int]]


class SnapshotRequestV2(SnapshotRequest):
    previews: set[UUID]


def chat_router(graph: Callable[..., object]) -> APIRouter:
    api = APIRouter()

    @api.post(PATH)
    async def snapshot(
        request: SnapshotRequest, services: Services = Depends(graph)
    ) -> ChatSnapshot:
        with inbox_metrics.stage("snapshot"):
            return await services.conversations.snapshot(request.account_id, request.known)

    @api.post(PATH_V2)
    async def snapshot_v2(
        request: SnapshotRequestV2, services: Services = Depends(graph)
    ) -> ChatSnapshotV2:
        with inbox_metrics.stage("snapshot"):
            return await services.conversations.snapshot_v2(
                request.account_id, request.known, request.previews
            )

    return api


async def _fetch(owner: str, account_id: UUID, known: Counts) -> tuple[ChatSnapshot, Counts]:
    request = SnapshotRequest(
        account_id=account_id,
        known={mid: count.version for mid, count in known.items()},
    )
    with inbox_metrics.stage("chat"):
        raw = await transport.post(owner, PATH, request.model_dump(mode="json"))
    with inbox_metrics.stage("decode"):
        page = _snapshot.validate_python(raw)
        for item in page.items:
            validate_card(item)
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


async def _fetch_v2(
    owner: str, account_id: UUID, known: Counts, cache: PreviewCache | None
) -> tuple[ChatSnapshot, Counts]:
    previews = cache.capture(account_id, known) if cache else {}
    request = SnapshotRequestV2(
        account_id=account_id,
        known={mid: count.version for mid, count in known.items()},
        previews=set(previews),
    )
    with inbox_metrics.stage("chat"):
        raw = await transport.post(owner, PATH_V2, request.model_dump(mode="json"))
    with inbox_metrics.stage("decode"):
        page = _snapshot_v2.validate_python(raw)
    with inbox_metrics.stage("assemble"):
        items, counts = resolve_snapshot(account_id, known, page, previews, cache)
    if inbox_metrics.enabled:
        inbox_metrics.record("preview_hits", sum(r.last_message == "reuse" for r in page.items))
        inbox_metrics.record("count_hits", sum(r.unread_count is None for r in page.items))
    return ChatSnapshot(account_id, page.total, items, page.own_avatar_id, ()), counts


@dataclass(slots=True)
class InboxService:
    cache: Cache
    security: SystemPreviewReader
    use_v2: bool = False
    previews: PreviewCache | None = None
    snapshot_owner: str = "chat"

    async def chat_list(self, account_id: UUID) -> ChatList:
        with inbox_metrics.stage("security"):
            system = await self.security.preview(account_id)
        try:
            with inbox_metrics.stage("cache_read"):
                async with asyncio.timeout(_CACHE_TIMEOUT):
                    previous: Counts | None = await self.cache.read(account_id)
        except _CACHE_FAILURES as exc:
            telemetry.failure("inbox.read", exc)
            previous = None

        # A partial list looks like an expulsion. Retry only the private snapshot,
        # without resolving the session or recording user activity again.
        try:
            if self.use_v2:
                page, counts = await _fetch_v2(
                    self.snapshot_owner,
                    account_id,
                    previous or {},
                    self.previews if previous is not None else None,
                )
            else:
                page, counts = await _fetch(self.snapshot_owner, account_id, previous or {})
        except (ValidationError, InvalidSnapshot):
            inbox_metrics.record("invalid_snapshot", 1)
            try:
                page, counts = await _fetch(self.snapshot_owner, account_id, {})
            except (ValidationError, InvalidSnapshot):
                raise AppError("service_unavailable", 503) from None
            if self.previews and previous:
                self.previews.discard(account_id, previous)

        if previous is not None:
            try:
                with inbox_metrics.stage("cache_write"):
                    async with asyncio.timeout(_CACHE_TIMEOUT):
                        await self.cache.update(account_id, previous, counts)
            except _CACHE_FAILURES as exc:
                telemetry.failure("inbox.write", exc)

        # A reused count is represented by zero on the wire. Leave the
        # immutable chat row untouched if zero is also the confirmed value.
        inbox_metrics.record("rows", page.total)
        with inbox_metrics.stage("sort"):
            items = page.items
            if page.reuse:
                inbox_metrics.record("count_hits", len(page.reuse))
                reused = {mid for mid in page.reuse if counts[mid].unread_count}
                items = [
                    replace(item, unread_count=counts[item.membership_id].unread_count)
                    if item.membership_id in reused
                    else item
                    for item in page.items
                ]
            items.sort(key=lambda item: item.sort_key, reverse=True)
        return ChatList(items, system, page.own_avatar_id)


def router(
    database: transport.Database,
    actor: Callable[..., object],
    use_v2: bool = False,
    previews: PreviewCache | None = None,
    snapshot_owner: str = "chat",
    combined: Callable[..., object] | None = None,
) -> APIRouter:
    api = APIRouter(prefix="/chats", tags=["chats"])
    reader = InboxService(
        SqlCache(database),
        SecurityPreviewAdapter(RemoteSecurity()),
        use_v2,
        previews,
        snapshot_owner,
    )

    async def service() -> InboxService:
        return reader

    if combined is None:
        add_list_route(api, service, actor)
    else:

        async def per_request(sessions: InboxSessions = Depends(combined)) -> InboxService:
            return replace(reader, security=SecurityPreviewAdapter(sessions))

        add_list_route(api, per_request, actor)
    return api


@asynccontextmanager
async def running(
    database: transport.Database, previews: PreviewCache | None = None
) -> AsyncIterator[None]:
    cache = SqlCache(database)

    async def maintain() -> None:
        while True:
            if previews is not None:
                previews.prune()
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

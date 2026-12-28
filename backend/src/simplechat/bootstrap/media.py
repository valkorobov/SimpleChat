"""Split media transport. Neither side reads or writes the other service's tables."""

import asyncio
import logging
from datetime import datetime, timedelta
from functools import partial
from uuid import UUID

from sqlalchemy import and_, case, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from simplechat.bootstrap import transport
from simplechat.bootstrap.forwarding import COPY_TTL
from simplechat.bootstrap.transport import Database, Event, consume_once, emit
from simplechat.media.infrastructure.jobs import Payload, run_one, schedule
from simplechat.media.infrastructure.persistence.models import AssetRow
from simplechat.media.infrastructure.storage import Storage
from simplechat.shared import telemetry
from simplechat.shared.runtime import SystemClock

logger = logging.getLogger(__name__)
COMMANDS = "media.commands.v1"
EVENTS = "media.events.v1"
GROUP = "media"
TERMINAL = ("cancelled", "expired", "rejected")
RECHECK_SECONDS = 2.0


async def _publish(session: AsyncSession, asset: UUID, kind: str, payload: Payload) -> None:
    await emit(session, EVENTS, asset, kind, payload)


async def receive_command(session: AsyncSession, event: Event) -> bool:
    return await schedule(session, event.key, event.kind, event.payload, _publish)


async def _accept(database: Database, ready: asyncio.Event, event: Event) -> None:
    # A new inbox marker may only replay an existing result to the outbox.
    if await transport.apply_once(database, GROUP, receive_command, event):
        ready.set()


async def receive_result(session: AsyncSession, event: Event) -> None:
    row = await session.get(AssetRow, event.key, with_for_update=True)
    data = event.payload
    if not row or str(row.upload_id) != data["upload_id"]:
        return
    now = SystemClock().now()
    if event.kind == "media.deleted":
        if data["private"] and row.status in TERMINAL:
            row.removed = True
        if data["incoming"]:
            row.input_removed = True
        row.available_at = now
        return
    if row.status != "processing":
        return
    row.available_at = now
    row.lease = None
    if row.created_at <= now - timedelta(days=1):
        row.status = "expired"
    elif event.kind == "media.rejected":
        row.status = "rejected"
        row.reason = data["reason"]
    elif event.kind == "media.copied" and row.copy_from:
        row.status = "expired" if row.created_at <= now - COPY_TTL else "ready"
    elif event.kind == "media.ready" and not row.copy_from:
        row.status = "ready"
        row.digest = data["digest"]
        row.content_type = data["content_type"]
        row.content_size = data["content_size"]
        row.has_preview = data["has_preview"]
        if row.kind == "voice":
            row.waveform = data.get("waveform")
        row.width, row.height = data["width"], data["height"]
        row.duration = data["duration"]
    else:
        raise ValueError("unknown_media_result")


async def reconcile(db: Database, now: datetime) -> int:
    """Expire uploads, collect staging objects and resume work left by the old API."""
    expire = and_(
        AssetRow.status.in_(("pending", "processing", "ready")),
        or_(
            AssetRow.created_at <= now - timedelta(days=1),
            and_(AssetRow.forward_key.is_not(None), AssetRow.created_at <= now - COPY_TTL),
        ),
    )
    pending = or_(
        AssetRow.status == "processing",
        and_(AssetRow.status.in_(TERMINAL), ~AssetRow.removed),
        and_(
            ~AssetRow.input_removed,
            AssetRow.status.not_in(("pending", "processing")),
            # A signed PUT remains valid for 10 minutes. Deleting its key
            # too early would allow a second write with the original grant.
            AssetRow.created_at <= now - timedelta(minutes=11),
        ),
    )
    async with db.begin() as session:
        due = (
            select(AssetRow.id)
            .where(or_(expire, and_(pending, AssetRow.available_at <= now)))
            .order_by(AssetRow.available_at)
            .limit(64)
            .with_for_update(skip_locked=True)
        )
        # Updating status reuses the same transactional outbox trigger as the
        # HTTP path, including its retry deadline on the authoritative row.
        ids = await session.scalars(
            update(AssetRow)
            .where(AssetRow.id.in_(due))
            .values(status=case((expire, "expired"), else_=AssetRow.status))
            .returning(AssetRow.id)
            .execution_options(synchronize_session=False)
        )
        return len(ids.all())


async def _cleanup(db: Database) -> None:
    while True:
        try:
            if await reconcile(db, SystemClock().now()):
                continue
        except (SQLAlchemyError, OSError, TimeoutError):
            logger.warning("Asset reconciliation unavailable, retrying")
        await asyncio.sleep(10)


async def _work(db: Database, storage: Storage, ready: asyncio.Event) -> None:
    async def idle(deadline: datetime | None) -> None:
        # A retry can become due before the next cross-replica reconciliation.
        delay = RECHECK_SECONDS
        if deadline is not None:
            delay = min(delay, (deadline - SystemClock().now()).total_seconds())
        try:
            async with asyncio.timeout(delay):
                await ready.wait()
            source = "signal"
        except TimeoutError:
            source = "timer"
        telemetry.metrics.queue_wakes.add(1, {"queue": "media", "source": source})

    initialized = False
    while True:
        try:
            if not initialized:
                await asyncio.to_thread(storage.init)
                initialized = True
            # A command committed during the query must still wake the waiter.
            ready.clear()
            await run_one(db, storage, _publish, SystemClock().now(), on_idle=idle)
        except Exception as exc:
            logger.warning("Media jobs unavailable (%s), retrying", type(exc).__name__)
            await asyncio.sleep(5)


async def run_chat(database: Database) -> None:
    async with asyncio.TaskGroup() as group:
        group.create_task(consume_once(database, "chat-media", [EVENTS], receive_result))
        group.create_task(_cleanup(database))


async def run_media(database: Database, storage: Storage) -> None:
    ready = asyncio.Event()
    async with asyncio.TaskGroup() as group:
        group.create_task(transport.consume(GROUP, [COMMANDS], partial(_accept, database, ready)))
        group.create_task(_work(database, storage, ready))

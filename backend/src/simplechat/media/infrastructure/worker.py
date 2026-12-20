"""Database-backed processing jobs. No chat or database lock is held during I/O."""

import asyncio
import logging
from datetime import datetime, timedelta
from hashlib import sha256
from uuid import UUID, uuid4

from pydantic import BaseModel, Field
from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from simplechat.media.domain import Purpose
from simplechat.shared.runtime import SystemClock

from .persistence.models import AssetRow as Row
from .processing import Processed, Rejected, process
from .storage import Storage

logger = logging.getLogger(__name__)
type Database = async_sessionmaker[AsyncSession]


class ProcessCommand(BaseModel):
    id: UUID
    upload_id: UUID
    size: int = Field(strict=True, gt=0, le=104857600)
    kind: Purpose
    mime: str = Field(max_length=128)
    suffix: str = Field(pattern=r"^([.][a-z0-9]{2,4})?$")

    @property
    def name(self) -> str:
        return "upload" + self.suffix


def prepare(storage: Storage, row: Row | ProcessCommand) -> tuple[Processed, str]:
    data = storage.get(f"incoming/{row.upload_id}", row.size)
    if len(data) != row.size:
        raise Rejected("size_mismatch")
    # Keep a private immutable input for retries, never process a client-writable URL.
    frozen = f"objects/{row.id}/source"
    storage.put(frozen, data, "application/octet-stream")
    result = process(data, row.kind, row.name, row.mime)
    storage.put(f"objects/{row.id}/content", result.content, result.mime)
    if result.preview:
        storage.put(f"objects/{row.id}/preview", result.preview, "image/jpeg")
    storage.remove(frozen)
    return result, sha256(data).hexdigest()


async def run_one(db: Database, storage: Storage, now: datetime) -> bool:
    async with db.begin() as session:
        task = await session.scalar(
            select(Row)
            .where(
                Row.status == "processing",
                Row.available_at <= now,
                Row.created_at > now - timedelta(days=1),
            )
            .order_by(Row.available_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if not task:
            return False
        lease = task.lease = uuid4()
        task.available_at = now + timedelta(minutes=15)
        await session.flush()
        session.expunge(task)
    result = None
    reason = None
    try:
        result, digest = await asyncio.to_thread(prepare, storage, task)
    except Rejected as e:
        reason = str(e)
    except Exception:
        logger.warning("Media processing temporarily unavailable, retrying")
    async with db.begin() as session:
        row = await session.scalar(
            select(Row).where(Row.id == task.id, Row.lease == lease).with_for_update()
        )
        if row:
            row.lease = None
            row.available_at = now
            if row.status != "processing":
                # A cancel or a group closure may have raced the worker.
                row.removed = False
            elif reason:
                row.status = "rejected"
                row.reason = reason
            elif result:
                row.status = "ready"
                row.digest = digest
                row.content_type = result.mime
                row.content_size = len(result.content)
                row.has_preview = result.preview is not None
                row.width = result.width
                row.height = result.height
                row.duration = result.duration
            else:
                row.available_at = now + timedelta(seconds=30)
    return True


async def cleanup(db: Database, storage: Storage, now: datetime) -> bool:
    async with db.begin() as session:
        await session.execute(
            update(Row)
            .where(
                Row.status.in_(("pending", "processing", "ready")),
                Row.created_at <= now - timedelta(days=1),
            )
            .values(status="expired", available_at=now)
        )
        # Never clear the write-once key while the signed grant is still valid.
        input_due = and_(
            Row.created_at <= now - timedelta(minutes=11),
            ~Row.input_removed,
            Row.status.not_in(("pending", "processing")),
        )
        private_due = and_(~Row.removed, Row.status.in_(("expired", "rejected", "cancelled")))
        row = await session.scalar(
            select(Row)
            .where(or_(input_due, private_due), Row.available_at <= now)
            .order_by(Row.available_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if not row:
            return False
        incoming = not row.input_removed and row.created_at <= now - timedelta(minutes=11)
        private = not row.removed and row.status in {"expired", "rejected", "cancelled"}
        row.available_at = now + timedelta(minutes=1)
        identifier, upload_id = row.id, row.upload_id
    if incoming:
        await asyncio.to_thread(storage.remove, f"incoming/{upload_id}")
    if private:
        for variant in ("source", "content", "preview"):
            await asyncio.to_thread(storage.remove, f"objects/{identifier}/{variant}")
    async with db.begin() as session:
        await session.execute(
            update(Row)
            .where(Row.id == identifier)
            .values(
                **({"input_removed": True} if incoming else {}),
                **({"removed": True} if private else {}),
            )
        )
    return True


async def worker(db: Database, storage: Storage) -> None:
    initialized = False
    while True:
        try:
            if not initialized:
                await asyncio.to_thread(storage.init)
                initialized = True
            now = SystemClock().now()
            busy = await cleanup(db, storage, now)
            if not await run_one(db, storage, now) and not busy:
                await asyncio.sleep(1)
        except Exception:
            logger.warning("Media worker unavailable, retrying")
            await asyncio.sleep(10)

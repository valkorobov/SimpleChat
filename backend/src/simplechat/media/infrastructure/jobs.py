"""Durable Media jobs. The consumer only commits a small intent, never S3 I/O."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, StrictBool
from sqlalchemy import func, select, true
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from simplechat.shared import telemetry
from simplechat.shared.runtime import SystemClock

from .persistence.models import MediaJob
from .processing import Rejected
from .storage import Storage
from .worker import Database, ProcessCommand, prepare

logger = logging.getLogger(__name__)
type Payload = dict[str, Any]
type Publish = Callable[[AsyncSession, UUID, str, Payload], Awaitable[None]]


class CopyCommand(BaseModel):
    upload_id: UUID
    source_id: UUID
    size: int
    preview: StrictBool


class DeleteCommand(BaseModel):
    upload_id: UUID
    private: StrictBool
    incoming: StrictBool


async def schedule(
    session: AsyncSession, asset: UUID, kind: str, payload: Payload, publish: Publish
) -> bool:
    """Keep one job per asset and report whether it became ready for processing."""
    if kind == "media.process":
        args = ProcessCommand(id=asset, **payload).model_dump(mode="json", exclude={"id"})
    elif kind == "media.copy":
        args = CopyCommand.model_validate(payload).model_dump(mode="json")
    elif kind == "media.delete":
        args = DeleteCommand.model_validate(payload).model_dump(mode="json")
    else:
        raise ValueError("unknown_media_command")

    now = SystemClock().now()
    created = await session.scalar(
        insert(MediaJob)
        .values(id=asset, kind=kind, payload=args, available_at=now)
        .on_conflict_do_nothing()
        .returning(MediaJob.id)
    )
    if created:
        return True
    job = await session.get(MediaJob, asset, with_for_update=True)
    assert job is not None
    if job.payload["upload_id"] != args["upload_id"]:
        raise ValueError("media_upload_conflict")
    if kind in ("media.process", "media.copy"):
        # A command may be reissued by Chat after downtime. Never overwrite an
        # attached object or resurrect a cancelled upload by decoding it again.
        if job.kind in ("media.ready", "media.rejected", "media.copied"):
            await publish(session, asset, job.kind, job.payload)
        return False
    if job.kind in ("media.delete", "media.deleted"):
        # A later staging cleanup must retain the private-object tombstone,
        # including a pending retry set while a delete was already leased.
        args = job.payload | args
        for flag in ("private", "incoming"):
            args[flag] |= job.payload[flag]
        if job.kind == "media.deleted" and args == job.payload:
            await publish(session, asset, job.kind, job.payload)
            return False
    changed = (job.kind, job.payload) != (kind, args)
    job.kind, job.payload = kind, args
    job.traceparent = telemetry.parent()
    # A running decoder might still write objects. Do not start deleting until
    # it has completed or its lease has expired.
    if job.lease:
        return False
    if not changed and job.available_at is not None and job.available_at <= now:
        return False
    job.available_at = now
    return True


def _execute(storage: Storage, task: MediaJob) -> tuple[str, Payload]:
    if task.kind == "media.delete":
        command = DeleteCommand.model_validate(task.payload)
        if command.private:
            for name in ("source", "content", "preview"):
                storage.remove(f"objects/{task.id}/{name}")
        if command.incoming:
            storage.remove(f"incoming/{command.upload_id}")
        # Keep the local retry marker out of the result sent to Chat.
        return "media.deleted", command.model_dump(mode="json")

    if task.kind == "media.copy":
        copy = CopyCommand.model_validate(task.payload)
        for variant in ["content", "preview"] if copy.preview else ["content"]:
            key = f"objects/{copy.source_id}/{variant}"
            target = f"objects/{task.id}/{variant}"
            size = storage.size(key)
            if not size or (variant == "content" and size != copy.size):
                return "media.rejected", {
                    "upload_id": str(copy.upload_id),
                    "reason": "copy_missing",
                }
            storage.copy(key, target)
            if storage.size(target) != size:
                raise OSError("copy_size")
        return "media.copied", {"upload_id": str(copy.upload_id)}
    source = ProcessCommand(id=task.id, **task.payload)
    try:
        result, digest = prepare(storage, source)
    except Rejected as exc:
        return "media.rejected", {"upload_id": str(source.upload_id), "reason": str(exc)}
    return "media.ready", {
        "upload_id": str(source.upload_id),
        "digest": digest,
        "content_type": result.mime,
        "content_size": len(result.content),
        "has_preview": bool(result.preview),
        "width": result.width,
        "height": result.height,
        "duration": result.duration,
        **({"waveform": result.waveform} if result.waveform else {}),
    }


async def run_one(
    db: Database,
    storage: Storage,
    publish: Publish,
    now: datetime,
    *,
    on_idle: Callable[[datetime | None], Awaitable[None]] | None = None,
) -> bool:
    # One round trip even for an empty queue. Only a due job can be locked.
    # A due row held by another worker must not cause an immediate retry.
    due = (
        select(MediaJob)
        .where(MediaJob.available_at <= now)
        .order_by(MediaJob.available_at)
        .limit(1)
        .with_for_update(skip_locked=True)
        .cte("due")
    )
    upcoming = (
        select(func.min(MediaJob.available_at).label("deadline"))
        .where(MediaJob.available_at > now)
        .subquery()
    )
    async with db.begin() as session:
        task, deadline = (
            await session.execute(
                select(aliased(MediaJob, due), upcoming.c.deadline).select_from(
                    upcoming.outerjoin(due, true())
                )
            )
        ).one()
        if task is not None:
            assert task.available_at is not None
            age = (now - task.available_at).total_seconds()
            task.lease = uuid4()
            task.available_at = now + timedelta(minutes=15)
            await session.flush()
            session.expunge(task)

    if task is None:
        telemetry.metrics.queue_checks.add(1, {"queue": "media", "result": "empty"})
        if on_idle is not None:
            await on_idle(deadline)
        return False
    telemetry.metrics.queue_checks.add(1, {"queue": "media", "result": "claimed"})
    telemetry.metrics.queue_wait.record(age, {"queue": "media"})
    with telemetry.span("media.job", source=task.traceparent, linked=True):
        return await _process(db, storage, publish, now, task)


async def _process(
    db: Database, storage: Storage, publish: Publish, now: datetime, task: MediaJob
) -> bool:
    try:
        result = await asyncio.to_thread(_execute, storage, task)
    except Exception as error:
        telemetry.failure("media.job", error)
        logger.warning("Media storage or scanner unavailable, retrying")
        result = None

    async with db.begin() as session:
        job = await session.get(MediaJob, task.id, with_for_update=True)
        if job is None:
            return True
        if job.lease != task.lease:
            # An expired decoder may have written private keys after the new
            # worker removed them. Never clear another worker's lease. Changing
            # its payload makes it schedule a fresh pass when it finishes.
            if (
                task.kind in ("media.process", "media.copy")
                and job.kind in ("media.delete", "media.deleted")
                and job.payload["private"]
            ):
                job.kind = "media.delete"
                if job.lease:
                    job.payload = job.payload | {"_cleanup_after": str(task.lease)}
                else:
                    job.available_at = now
            return True
        job.lease = None
        if (job.kind, job.payload) != (task.kind, task.payload):
            # A delete overtook decoding, or the cleanup changed in flight.
            job.available_at = now
        elif result is None:
            job.available_at = now + timedelta(seconds=30)
        else:
            job.kind, job.payload = result
            job.available_at = None
            await publish(session, job.id, job.kind, job.payload)
    return True

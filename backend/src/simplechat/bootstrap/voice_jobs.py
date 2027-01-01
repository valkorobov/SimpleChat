"""Small durable queue in chat_db. No transaction spans a worker's wait or media I/O."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from hashlib import sha256
from math import ceil
from time import monotonic
from typing import NamedTuple
from uuid import UUID, uuid4

from sqlalchemy import delete, or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from simplechat.bootstrap.limits import RateLimited
from simplechat.bootstrap.transport import Database
from simplechat.conversations.infrastructure.persistence.models import ChatRow, MembershipRow
from simplechat.media.infrastructure.persistence.models import AssetRow
from simplechat.messaging.infrastructure.persistence.models import MessageRow
from simplechat.messaging.infrastructure.persistence.models import VoiceTranscriptionRow as Job
from simplechat.shared import telemetry
from simplechat.shared.errors import AppError
from simplechat.shared.runtime import SystemClock

# Bump this identity with the pinned weights, language or decoding parameters.
MODEL = "tinyasr-f485418f-ru-beam1"
WAIT = timedelta(minutes=10)
RUN = timedelta(minutes=8)
LEASE = timedelta(seconds=60)
COOLDOWN = timedelta(seconds=10)
FAILURE_TTL = timedelta(hours=1)
PENDING = ("queued", "running")


class Audio(NamedTuple):
    asset: UUID
    size: int


@asynccontextmanager
async def _transaction(database: Database) -> AsyncIterator[AsyncSession]:
    try:
        async with database.begin() as db:
            yield db
    except (SQLAlchemyError, OSError, TimeoutError) as exc:
        # Never log parameters or the transcript, including on rejected SQL writes.
        telemetry.failure("transcription.database", exc)
        raise AppError("transcription_unavailable", 503) from None


async def _audio(
    db: AsyncSession, message: UUID, actor: UUID, membership: UUID, *, lock: bool = False
) -> Audio | None:
    # Same read predicate as conversations._ACCESS and Media.download: a block
    # prevents writing, not reading. The upload's membership is the sender's.
    query = (
        select(AssetRow.id, AssetRow.content_size, MembershipRow.id)
        .select_from(MessageRow)
        .join(AssetRow, AssetRow.id == MessageRow.asset_id)
        .join(ChatRow, ChatRow.id == MessageRow.chat_id)
        .join(MembershipRow, MembershipRow.chat_id == ChatRow.id)
        .where(
            MessageRow.id == message,
            MessageRow.kind == "voice",
            MessageRow.deleted_at.is_(None),
            MembershipRow.account_id == actor,
            ChatRow.closed_at.is_(None),
            or_(ChatRow.saved_owner_id.is_(None), ChatRow.saved_owner_id == actor),
            AssetRow.message_id == message,
            AssetRow.chat_id == MessageRow.chat_id,
            AssetRow.kind == "voice",
            AssetRow.status == "attached",
            AssetRow.removed.is_(False),
            AssetRow.content_type == "audio/mp4",
            AssetRow.content_size.between(1, 4 * 1024 * 1024 - 1),
            AssetRow.duration.between(1, 300),
        )
    )
    if lock:
        # Prevent insertion after the detach trigger or membership cascade fired.
        query = query.with_for_update(of=[MessageRow, MembershipRow], read=True)
    row = (await db.execute(query)).one_or_none()
    if row is None:
        return None
    asset, size, current = row
    if current != membership:
        raise AppError("stale_membership", 409)
    assert size is not None
    return Audio(asset, size)


async def _authorized(db: AsyncSession, job: Job) -> Audio | None:
    if job.model != MODEL or not job.account_id or not job.membership_id:
        return None
    try:
        result = await _audio(db, job.message_id, job.account_id, job.membership_id)
    except AppError:  # Membership changed during the lease.
        return None
    return result if result and result.asset == job.asset_id else None


def _view(job: Job | None, audio: Audio, now: datetime) -> dict[str, object]:
    if not job or job.asset_id != audio.asset or job.model != MODEL:
        return {"state": "absent"}
    if job.state in PENDING:
        if job.expires_at + FAILURE_TTL <= now:
            return {"state": "absent"}
        if job.expires_at <= now:
            return {"state": "failed", "retryable": True, "retry_of": job.job_id}
        return {"state": job.state, "poll_after_ms": 2000 if job.state == "running" else 4000}
    if job.expires_at <= now:
        return {"state": "absent"}
    if job.state == "ready":
        return {"state": "ready", "text": job.transcript}
    if job.state == "failed":
        if job.failure == "temporary":
            return {"state": "failed", "retryable": True, "retry_of": job.job_id}
        return {"state": "failed", "retryable": False}
    return {"state": "no_speech"}


def _complete(job: Job, now: datetime, transcript: str | None, failure: str | None) -> None:
    job.account_id = job.membership_id = None
    job.lease = job.lease_until = None
    job.finished_at = now
    job.expires_at = now + (FAILURE_TTL if failure else timedelta(days=7))
    job.failure = failure
    job.transcript = transcript or None
    job.state = "failed" if failure else "ready" if transcript else "no_speech"


def _retry(job: Job, now: datetime, *, deferred: bool = False) -> None:
    if deferred:
        job.attempts -= 1
    deadline = job.created_at + WAIT
    if job.attempts >= 2 or now >= deadline:
        _complete(job, now, None, "temporary")
        return
    job.lease = job.lease_until = None
    job.state = "queued"
    job.available_at = now + timedelta(seconds=10 if deferred else 3 + job.job_id.int % 5)
    job.expires_at = deadline
    telemetry.metrics.transcriptions.add(1, {"event": "deferred" if deferred else "retry"})


async def _pending(db: AsyncSession, now: datetime) -> list[Job]:
    # Only admission and claiming share this transaction lock, across all Chat
    # processes. Renewals and results take the specific job's row lock.
    await db.execute(text("SELECT pg_advisory_xact_lock(72017, 1)"))
    rows = await db.scalars(
        select(Job).where(Job.state.in_(PENDING)).order_by(Job.created_at).with_for_update()
    )
    pending = []
    for job in rows:
        if job.model != MODEL:
            await db.delete(job)
            continue
        if job.expires_at <= now:
            # Use the actual deadline, even when cleanup or a retry comes much later.
            _complete(job, job.expires_at, None, "temporary")
        elif job.lease_until is not None and job.lease_until <= now:
            _retry(job, now)
        if job.state in PENDING:
            pending.append(job)
    # Free the unique running slot before leasing a different row.
    await db.flush()
    return pending


async def cleanup(db: AsyncSession, *, disabled: bool) -> None:
    now = SystemClock().now()
    if disabled:
        await db.execute(delete(Job).where(Job.state.in_(PENDING)))
    else:
        await _pending(db, now)
    expired = (
        select(Job.message_id)
        .where(Job.expires_at <= now, Job.state.not_in(PENDING))
        .order_by(Job.expires_at)
        .limit(100)
        .with_for_update(skip_locked=True)
    )
    await db.execute(
        delete(Job).where(Job.message_id.in_(expired)).execution_options(synchronize_session=False)
    )


class VoiceJobs:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.ready = asyncio.Event()

    async def disable(self) -> None:
        async with _transaction(self.database) as db:
            await db.execute(delete(Job).where(Job.state.in_(PENDING)))

    async def status(
        self, account: UUID, membership: UUID, message: UUID, *, include_result: bool
    ) -> dict[str, object]:
        async with _transaction(self.database) as db:
            await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            audio = await _audio(db, message, account, membership)
            if not audio:
                raise AppError("transcription_not_found", 404)
            # Local-only readers still need fresh authorization, even when they
            # hold a transcript in memory. Keep previous server results private.
            if not include_result:
                return {"state": "absent"}
            return _view(await db.get(Job, message), audio, SystemClock().now())

    async def request(
        self, account: UUID, membership: UUID, message: UUID, retry_of: UUID | None
    ) -> dict[str, object]:
        async with _transaction(self.database) as db:
            audio = await _audio(db, message, account, membership, lock=True)
            if not audio:
                raise AppError("transcription_not_found", 404)
            now = SystemClock().now()
            pending = await _pending(db, now)
            job = await db.get(Job, message, with_for_update=True)
            view = _view(job, audio, now)
            retry = retry_of and view.get("retry_of") == retry_of
            if (view["state"] != "absent" or retry_of is not None) and not retry:
                telemetry.metrics.transcriptions.add(
                    1, {"event": "reuse", "state": str(view["state"])}
                )
                return view
            if retry and job and job.finished_at:
                wait = (job.finished_at + COOLDOWN - now).total_seconds()
                if wait > 0:
                    raise RateLimited(ceil(wait))
            if len(pending) >= 8 or sum(row.account_id == account for row in pending) >= 2:
                telemetry.metrics.transcriptions.add(1, {"event": "full"})
                raise RateLimited(10)
            if job:
                await db.delete(job)
                await db.flush()
            job = Job(
                message_id=message,
                asset_id=audio.asset,
                job_id=uuid4(),
                model=MODEL,
                account_id=account,
                membership_id=membership,
                state="queued",
                created_at=now,
                available_at=now,
                expires_at=now + WAIT,
                attempts=0,
            )
            db.add(job)
            await db.execute(text("NOTIFY voice_transcription"))
        self.ready.set()
        telemetry.metrics.transcriptions.add(1, {"event": "queued"})
        return _view(job, audio, now)

    async def _take(self) -> tuple[dict[str, UUID] | None, float]:
        async with _transaction(self.database) as db:
            now = SystemClock().now()
            rows = await _pending(db, now)
            wait = 20.0
            if any(row.state == "running" for row in rows):
                return None, wait
            for job in rows:
                if job.available_at > now:
                    wait = min(wait, (job.available_at - now).total_seconds())
                    continue
                if not await _authorized(db, job):
                    await db.delete(job)
                    continue
                job.state = "running"
                job.attempts += 1
                job.started_at = now
                job.expires_at = now + RUN
                job.lease = uuid4()
                job.lease_until = now + LEASE
                job.receipt = None
                telemetry.metrics.queue_wait.record(
                    (now - job.created_at).total_seconds(), {"queue": "transcription"}
                )
                return {"job_id": job.job_id, "lease": job.lease}, 0.0
            return None, wait

    async def claim(self, disconnected: Callable[[], Awaitable[bool]]) -> dict[str, UUID] | None:
        deadline = monotonic() + 20
        # A long poll may outlive its worker. Recheck before taking the only
        # running slot, including on a wakeup or a delayed retry.
        while monotonic() < deadline and not await disconnected():
            self.ready.clear()
            result, wait = await self._take()
            remaining = deadline - monotonic()
            if result or remaining <= 0:
                return result
            try:
                await asyncio.wait_for(self.ready.wait(), timeout=min(wait, remaining))
            except TimeoutError:
                pass
        return None

    async def _lease(self, job_id: UUID, lease: UUID, *, renew: bool) -> Audio:
        async with _transaction(self.database) as db:
            job = await _current(db, job_id)
            now = SystemClock().now()
            _validate(job, lease, now)
            audio = await _authorized(db, job)
            if audio:
                if renew:
                    job.lease_until = min(now + LEASE, job.expires_at)
                return audio
            await db.delete(job)
        raise AppError("transcription_not_found", 404)

    async def resolve(self, job_id: UUID, lease: UUID) -> Audio:
        return await self._lease(job_id, lease, renew=False)

    async def renew(self, job_id: UUID, lease: UUID) -> None:
        await self._lease(job_id, lease, renew=True)

    async def finish(
        self, job_id: UUID, lease: UUID, transcript: str | None, error: str | None
    ) -> None:
        async with _transaction(self.database) as db:
            job = await _current(db, job_id)
            now = SystemClock().now()
            payload = "error:" + error if error else "text:" + (transcript or "")
            receipt = sha256(lease.bytes + payload.encode()).digest()
            if job.receipt == receipt:
                return
            _validate(job, lease, now)
            if await _authorized(db, job):
                job.receipt = receipt
                if error in ("temporary", "deferred"):
                    _retry(job, now, deferred=error == "deferred")
                else:
                    _complete(job, now, transcript.strip() if transcript else None, error)
                telemetry.metrics.transcriptions.add(1, {"event": "finish", "state": job.state})
                return
            await db.delete(job)
        raise AppError("transcription_not_found", 404)


async def _current(db: AsyncSession, job_id: UUID) -> Job:
    job = await db.scalar(select(Job).where(Job.job_id == job_id).with_for_update())
    if not job:
        raise AppError("transcription_not_found", 404)
    return job


def _validate(job: Job, lease: UUID, now: datetime) -> None:
    if (
        job.state != "running"
        or job.lease != lease
        or not job.lease_until
        or now >= min(job.expires_at, job.lease_until)
    ):
        raise AppError("transcription_not_found", 404)

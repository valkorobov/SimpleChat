"""Claim one delivery at a time and verify current visibility before every attempt."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from cryptography.exceptions import InvalidTag
from sqlalchemy import delete, exists, func, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from simplechat.notifications.application.delivery import (
    MAX_ATTEMPTS,
    Outcome,
    PushAccess,
    Sender,
    alert,
)
from simplechat.notifications.infrastructure.apns import APNs
from simplechat.notifications.infrastructure.persistence import (
    PushDevice,
    PushJob,
    TokenKey,
    token_cipher,
)
from simplechat.shared import telemetry
from simplechat.shared.errors import AppError
from simplechat.shared.runtime import SystemClock

logger = logging.getLogger(__name__)
type Database = async_sessionmaker[AsyncSession]


@dataclass(frozen=True, slots=True)
class Lease:
    job_id: UUID
    lease_id: UUID
    device_id: UUID
    attempt: int
    traceparent: str | None = None


async def claim(database: Database) -> Lease | None:
    async with database.begin() as session:
        job = await session.scalar(
            select(PushJob)
            .where(PushJob.failed_at.is_(None), PushJob.available_at <= func.now())
            .order_by(PushJob.available_at)
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        if job is None:
            return None
        now = SystemClock().now()
        if job.attempts >= MAX_ATTEMPTS:
            job.failed_at = now
            job.lease = None
            job.last_error = "lease_expired"
            return None
        job.lease = uuid4()
        job.available_at = now + timedelta(seconds=60)
        job.attempts += 1
        return Lease(job.id, job.lease, job.device_id, job.attempts, job.traceparent)


# Read only the fields needed to route a neutral alert. A fresh membership for
# the same account, even in the same group, cannot satisfy this join.
_VISIBLE = text("""
    SELECT d.ciphertext,d.registered_at,m.chat_id,j.membership_id,j.event_id
    FROM push_jobs j JOIN push_devices d ON d.id=j.device_id
    JOIN sessions s ON s.id=d.session_id AND s.account_id=d.account_id
    LEFT JOIN messages msg ON msg.id=j.message_id
    LEFT JOIN memberships m ON m.id=j.membership_id AND m.chat_id=msg.chat_id
        AND m.account_id=d.account_id
    LEFT JOIN chats c ON c.id=m.chat_id
    LEFT JOIN security_events e ON e.id=j.event_id AND e.account_id=d.account_id
    LEFT JOIN security_preferences pref ON pref.account_id=e.account_id
    WHERE j.id=:id AND j.lease=:lease AND j.available_at>now()
      AND j.created_at>now()-interval '24 hours'
      AND s.client='ios' AND s.revoked_at IS NULL
      AND s.last_user_activity_at>now()-interval '2160 hours'
      AND (
        (e.important AND NOT e.superseded AND e.id>coalesce(pref.last_read_id,0)
         AND e.created_at>now()-interval '2160 hours')
        OR
        (c.closed_at IS NULL AND NOT m.muted AND NOT m.hidden
         AND msg.deleted_at IS NULL AND msg.created_seq>m.last_read_seq
         AND msg.sender_id<>d.account_id
         AND (c.kind='group' OR NOT EXISTS (
            SELECT 1 FROM user_blocks b WHERE
              (b.blocker_id=d.account_id AND b.blocked_id=msg.sender_id)
              OR (b.blocker_id=msg.sender_id AND b.blocked_id=d.account_id)
         )))
      )
""")


async def finish(
    database: Database, lease: Lease, outcome: Outcome, registered_at: datetime | None = None
) -> None:
    # A slow response may arrive after reassignment, re-registration or a lease
    # takeover. It must not delete a newer registration or release a newer lease.
    owned = (PushJob.id == lease.job_id, PushJob.lease == lease.lease_id)
    async with database.begin() as session:
        if outcome.invalid:
            removed = await session.scalar(
                delete(PushDevice)
                .where(
                    PushDevice.id == lease.device_id,
                    PushDevice.registered_at == registered_at,
                    exists().where(*owned),
                )
                .returning(PushDevice.id)
            )
            if removed:
                logger.warning("Removed invalid APNs device token")
                return
        if outcome.error is None or outcome.invalid:
            await session.execute(delete(PushJob).where(*owned))
            return
        now = SystemClock().now()
        delay = outcome.next_delay(lease.attempt)
        await session.execute(
            update(PushJob)
            .where(*owned)
            .values(
                lease=None,
                last_error=outcome.error,
                available_at=now + delay if delay else now,
                failed_at=None if delay else now,
            )
        )
        if not delay:
            logger.warning(
                "APNs delivery stopped after %d attempt(s): %s", lease.attempt, outcome.error
            )


@dataclass(frozen=True, slots=True)
class Destination:
    ciphertext: bytes
    registered_at: datetime
    chat_id: UUID | None
    membership_id: UUID | None
    event_id: int | None


async def _destination(
    database: Database, lease: Lease, access: PushAccess | None
) -> Destination | None:
    if access is None:
        async with database.begin() as session:
            row = (
                await session.execute(_VISIBLE, {"id": lease.job_id, "lease": lease.lease_id})
            ).one_or_none()
            return Destination(*row) if row is not None else None

    owned = (
        PushJob.id == lease.job_id,
        PushJob.lease == lease.lease_id,
        PushJob.device_id == lease.device_id,
        PushJob.available_at > func.now(),
        PushJob.created_at > func.now() - timedelta(hours=24),
    )
    async with database.begin() as session:
        candidate = (
            await session.execute(
                select(
                    PushDevice.account_id,
                    PushDevice.session_id,
                    PushJob.message_id,
                    PushJob.membership_id,
                    PushJob.event_id,
                )
                .join_from(PushJob, PushDevice)
                .where(*owned)
            )
        ).one_or_none()
    if candidate is None:
        return None

    # Do not reserve a database connection while waiting for Identity or Chat.
    account, session_id, message, membership, event = candidate
    if not await access.allowed(account, session_id, event_id=event):
        return None
    chat = None
    if message is not None and membership is not None:
        chat = await access.message_chat(account, message, membership)
        if chat is None:
            return None

    # Revocation, token reassignment and lease expiry can race the HTTP checks.
    # Read the encrypted token only after confirming we still own this job.
    async with database.begin() as session:
        current = await session.scalar(select(PushDevice).join(PushJob).where(*owned))
        if current is None:
            return None
        return Destination(current.ciphertext, current.registered_at, chat, membership, event)


async def deliver(
    database: Database,
    sender: Sender,
    key: TokenKey,
    lease: Lease,
    access: PushAccess | None = None,
) -> None:
    try:
        row = await _destination(database, lease, access)
    except AppError:
        # A check outage is not consent to deliver or evidence of revocation.
        await finish(database, lease, Outcome("access_unavailable", retry=True))
        return
    if row is None:
        await finish(database, lease, Outcome())
        return
    encrypted = row.ciphertext
    try:
        token = token_cipher(key).decrypt(encrypted[:12], encrypted[12:], lease.device_id.bytes)
    except (ValueError, InvalidTag):
        await finish(database, lease, Outcome("invalid_ciphertext"))
        return
    try:
        async with asyncio.timeout(20):
            outcome = await sender.send(
                lease.job_id, token.hex(), alert(row.chat_id, row.membership_id, row.event_id)
            )
    except TimeoutError:
        outcome = Outcome("timeout", retry=True)
    await finish(database, lease, outcome, row.registered_at)


async def _run(
    database: Database, sender: Sender, key: TokenKey, access: PushAccess | None
) -> None:
    while True:
        try:
            lease = await claim(database)
            if lease is not None:
                with telemetry.span("push.deliver", source=lease.traceparent, linked=True):
                    await deliver(database, sender, key, lease, access)
                continue
        except (SQLAlchemyError, OSError, TimeoutError):
            logger.warning("Push queue unavailable, retrying")
        await asyncio.sleep(1)


async def worker(
    database: Database, apns: APNs, key: TokenKey, access: PushAccess | None = None
) -> None:
    try:
        async with asyncio.TaskGroup() as group:
            for _ in range(4):
                group.create_task(_run(database, apns, key, access))
    finally:
        await apns.close()

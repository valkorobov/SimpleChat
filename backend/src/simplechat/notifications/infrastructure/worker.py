"""Claim one delivery at a time and verify current visibility before every attempt."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic
from uuid import UUID, uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import case, delete, exists, func, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from simplechat.notifications.application.delivery import (
    MAX_ATTEMPTS,
    Alert,
    Channel,
    Client,
    Outcome,
    PushAccess,
    Sender,
    WebSender,
    neutral_payload,
    web_payload,
)
from simplechat.notifications.application.web import WebPolicy
from simplechat.notifications.infrastructure.persistence import (
    PushDevice,
    PushJob,
    WebPushState,
    decrypt_subscription,
    lock_registration,
)
from simplechat.notifications.infrastructure.preview import with_preview
from simplechat.shared import telemetry
from simplechat.shared.errors import AppError
from simplechat.shared.runtime import SystemClock

logger = logging.getLogger(__name__)
type Database = async_sessionmaker[AsyncSession]
LIFETIME = timedelta(hours=24)


@dataclass(frozen=True, slots=True)
class Lease:
    job_id: UUID
    lease_id: UUID
    device_id: UUID
    attempt: int
    traceparent: str | None = None
    channel: Channel = "apns"


async def claim(database: Database, channel: Channel = "apns") -> Lease | None:
    while True:
        async with database.begin() as session:
            job = await session.scalar(
                select(PushJob)
                .join(PushDevice)
                .where(
                    PushDevice.channel == channel,
                    PushJob.failed_at.is_(None),
                    PushJob.available_at <= func.now(),
                )
                .order_by(PushJob.available_at)
                .with_for_update(of=PushJob, skip_locked=True)
                .limit(1)
            )
            if job is None:
                telemetry.metrics.queue_checks.add(1, {"queue": channel, "result": "empty"})
                return None
            now = SystemClock().now()
            lease = None
            if job.attempts >= MAX_ATTEMPTS:
                job.failed_at = now
                job.lease = None
                job.last_error = "lease_expired"
            else:
                age = max(0.0, (now - job.available_at).total_seconds())
                job.lease = uuid4()
                job.available_at = now + timedelta(seconds=60)
                job.attempts += 1
                lease = Lease(
                    job.id, job.lease, job.device_id, job.attempts, job.traceparent, channel
                )

        if lease is not None:
            telemetry.metrics.queue_checks.add(1, {"queue": channel, "result": "claimed"})
            telemetry.metrics.queue_wait.record(age, {"queue": channel})
            return lease
        # Commit this failure and look for another due job without an idle wait.
        telemetry.metrics.queue_checks.add(1, {"queue": channel, "result": "exhausted"})


@dataclass(frozen=True, slots=True, repr=False)
class Destination:
    ciphertext: bytes
    registered_at: datetime
    payload: dict[str, object]
    session_id: UUID
    expires_at: datetime
    web_key_id: str | None = None
    revision: str | None = None


async def finish(
    database: Database, lease: Lease, outcome: Outcome, destination: Destination | None = None
) -> str:
    # A slow response may arrive after reassignment, re-registration or a lease
    # takeover. It must not delete a newer registration or release a newer lease.
    owned = (
        PushJob.id == lease.job_id,
        PushJob.lease == lease.lease_id,
        PushJob.available_at > func.clock_timestamp(),
    )
    async with database.begin() as session:
        if outcome.invalid and destination is not None:
            state = None
            if lease.channel == "web":
                await lock_registration(session, destination.session_id)
                state = await session.get(WebPushState, destination.session_id)
            if lease.channel == "apns" or (state and state.revision == destination.revision):
                removed = await session.scalar(
                    delete(PushDevice)
                    .where(
                        PushDevice.id == lease.device_id,
                        PushDevice.channel == lease.channel,
                        PushDevice.registered_at == destination.registered_at,
                        exists().where(*owned),
                    )
                    .returning(PushDevice.id)
                )
                if removed:
                    if state is not None:
                        state.revision = str(uuid4())
                    logger.warning("Removed invalid %s registration", lease.channel)
                    return "invalid"
        if outcome.error is None or outcome.invalid:
            await session.execute(delete(PushJob).where(*owned))
            return "invalid" if outcome.invalid else "accepted"
        now = SystemClock().now()
        delay = outcome.next_delay(lease.attempt)
        if delay and destination and now + delay >= destination.expires_at:
            delay = None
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
        if delay:
            return "retry"
        logger.warning("%s delivery stopped after %d attempt(s)", lease.channel, lease.attempt)
        return "auth_error" if outcome.error == "web_authorization" else "failed"


class _SettingsChanged(Exception):
    pass


async def _destination(
    database: Database, lease: Lease, access: PushAccess, policy: WebPolicy
) -> Destination | None:
    owned = (
        PushJob.id == lease.job_id,
        PushJob.lease == lease.lease_id,
        PushJob.device_id == lease.device_id,
        PushDevice.channel == lease.channel,
        PushJob.available_at > func.now(),
        PushJob.created_at > func.now() - LIFETIME,
        # Check again both before and after the access RPCs. An old producer
        # can still enqueue a disabled category during a rolling upgrade.
        or_(
            PushDevice.channel == "apns",
            func.num_nonnulls(
                PushDevice.web_message_since,
                PushDevice.web_membership_since,
                PushDevice.web_security_since,
                PushDevice.web_call_since,
            )
            == 0,
            case(
                (PushJob.message_id.is_not(None), PushDevice.web_message_since),
                (PushJob.membership_seq.is_not(None), PushDevice.web_membership_since),
                else_=PushDevice.web_security_since,
            )
            <= PushJob.created_at,
        ),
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
                    PushJob.membership_seq,
                    PushJob.created_at,
                    PushDevice.preview_version,
                    PushDevice.preview_public_key.is_not(None).label("ios_preview"),
                    PushDevice.web_mode,
                    WebPushState.revision,
                )
                .join_from(PushJob, PushDevice)
                .outerjoin(WebPushState, WebPushState.session_id == PushDevice.session_id)
                .where(*owned)
            )
        ).one_or_none()
    if candidate is None:
        return None

    # Do not reserve a database connection while waiting for Identity or Chat.
    account, sid = candidate.account_id, candidate.session_id
    membership, event, seq = candidate.membership_id, candidate.event_id, candidate.membership_seq
    client: Client = "web" if lease.channel == "web" else "ios"
    if client == "web":
        if not candidate.revision or not policy.allows(account, candidate.created_at):
            return None
        detailed = candidate.web_mode == "full"
    else:
        detailed = candidate.ios_preview
    alert: Alert | None
    if event is not None:
        # Identity checks the live session and visibility of the event in one snapshot.
        alert = await access.security(account, sid, event, detailed=detailed, client=client)
    else:
        if membership is None or not await access.allowed(account, sid, client=client):
            return None
        if candidate.message_id is not None:
            alert = await access.message(
                account, candidate.message_id, membership, detailed=detailed
            )
        elif seq is not None and (client == "web" or candidate.preview_version == 1):
            alert = await access.membership(account, membership, seq, detailed=detailed)
        else:
            return None
    if alert is None:
        return None

    # Revocation, reassignment, settings and lease expiry can race the HTTP checks.
    async with database.begin() as session:
        row = (
            await session.execute(
                select(PushDevice, WebPushState.revision)
                .join_from(PushDevice, PushJob)
                .outerjoin(WebPushState, WebPushState.session_id == PushDevice.session_id)
                .where(*owned)
            )
        ).one_or_none()
        if row is None:
            return None
        current, revision = row._tuple()
        expires_at = candidate.created_at + LIFETIME
        if client == "web":
            if not revision or not current.web_key_id:
                return None
            if revision != candidate.revision or current.web_mode != candidate.web_mode:
                raise _SettingsChanged
            payload = web_payload(
                alert,
                membership,
                event,
                job_id=lease.job_id,
                binding_id=lease.device_id,
                revision=revision,
                detailed=detailed,
            )
            return Destination(
                current.ciphertext,
                current.registered_at,
                payload,
                sid,
                expires_at,
                current.web_key_id,
                revision,
            )
        if seq is not None and current.preview_version != 1:
            return None
        public_key = current.preview_public_key if current.preview_version == 1 else None
        payload = with_preview(
            neutral_payload(alert, membership, event), alert.content, public_key, account
        )
        return Destination(current.ciphertext, current.registered_at, payload, sid, expires_at)


async def _send(sender: Sender | WebSender, key: AESGCM, lease: Lease, row: Destination) -> Outcome:
    encrypted = row.ciphertext
    try:
        if isinstance(sender, WebSender):
            if lease.channel != "web" or not row.web_key_id:
                return Outcome("wrong_channel")
            subscription = decrypt_subscription(key, lease.device_id, encrypted)
            ttl = min(300, int((row.expires_at - SystemClock().now()).total_seconds()))
            if ttl <= 0:
                return Outcome("expired")
            async with asyncio.timeout(15):
                return await sender.send(subscription, row.web_key_id, row.payload, ttl)
        if lease.channel != "apns":
            return Outcome("wrong_channel")
        token = key.decrypt(encrypted[:12], encrypted[12:], lease.device_id.bytes)
        async with asyncio.timeout(20):
            return await sender.send(lease.job_id, token.hex(), row.payload)
    except (ValueError, InvalidTag):
        return Outcome("invalid_ciphertext")
    except TimeoutError:
        return Outcome("timeout", retry=True)
    except Exception:
        # Provider exceptions may contain a private URL or a payload. Isolate
        # them from other workers and never forward the exception or its text.
        return Outcome("provider_unavailable", retry=True)


async def _attempt(
    database: Database, sender: Sender | WebSender, key: AESGCM, lease: Lease, access: PushAccess
) -> str:
    policy = sender.policy if isinstance(sender, WebSender) else WebPolicy()
    try:
        try:
            row = await _destination(database, lease, access, policy)
        except _SettingsChanged:
            # One immediate re-read. Repeated changes defer to a fresh attempt.
            row = await _destination(database, lease, access, policy)
    except AppError:
        return await finish(database, lease, Outcome("access_unavailable", retry=True))
    except _SettingsChanged:
        return await finish(database, lease, Outcome("settings_changed", retry=True))
    except ValueError:
        return await finish(database, lease, Outcome("invalid_payload"))
    if row is None:
        await finish(database, lease, Outcome())
        return "cancelled"
    outcome = await _send(sender, key, lease, row)
    return await finish(database, lease, outcome, row)


async def deliver(
    database: Database, sender: Sender | WebSender, key: AESGCM, lease: Lease, access: PushAccess
) -> None:
    started = monotonic()
    result = "error"
    try:
        result = await _attempt(database, sender, key, lease, access)
    finally:
        telemetry.metrics.push_attempt.record(
            monotonic() - started, {"channel": lease.channel, "result": result}
        )


async def _run(
    database: Database,
    sender: Sender | WebSender,
    key: AESGCM,
    access: PushAccess,
    dispatch: asyncio.Lock,
    ready: asyncio.Event,
) -> None:
    channel: Channel = "web" if isinstance(sender, WebSender) else "apns"
    while True:
        # Only one free sender per channel polls or waits. A commit racing
        # the query must remain visible until the wait, so clear before claim.
        async with dispatch:
            ready.clear()
            try:
                lease = await claim(database, channel)
            except (SQLAlchemyError, OSError, TimeoutError):
                logger.warning("Push queue unavailable for %s, retrying", channel)
                await asyncio.sleep(1)
                continue
            if lease is None:
                try:
                    async with asyncio.timeout(1):
                        await ready.wait()
                    source = "signal"
                except TimeoutError:
                    # Include retries, interrupted leases and writes by other replicas.
                    source = "timer"
                telemetry.metrics.queue_wakes.add(1, {"queue": channel, "source": source})
                continue

        # No dispatcher lock or database connection during provider I/O.
        try:
            with telemetry.span(
                "push.deliver",
                source=lease.traceparent,
                linked=True,
                attributes={"channel": channel},
            ):
                await deliver(database, sender, key, lease, access)
        except (SQLAlchemyError, OSError, TimeoutError):
            logger.warning("Push delivery unavailable for %s, retrying", channel)
            await asyncio.sleep(1)


async def worker(
    database: Database,
    sender: Sender | WebSender,
    key: AESGCM,
    access: PushAccess,
    ready: asyncio.Event,
) -> None:
    # Each provider has its own pool and independent dispatcher.
    concurrency = 2 if isinstance(sender, WebSender) else 4
    dispatch = asyncio.Lock()
    try:
        async with asyncio.TaskGroup() as group:
            for _ in range(concurrency):
                group.create_task(_run(database, sender, key, access, dispatch, ready))
    finally:
        await sender.close()

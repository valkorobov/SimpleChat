"""Split Notifications. Each internal query runs with its data owner's credentials."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from functools import partial
from typing import Literal
from uuid import UUID

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from simplechat.bootstrap import transport
from simplechat.bootstrap.push_queries import (
    PAGE,
    MembershipCheck,
    MessageCheck,
    SecurityCheck,
    SessionCheck,
)
from simplechat.bootstrap.transport import Event, post
from simplechat.notifications.application.delivery import (
    Channel,
    Client,
    MembershipAlert,
    MessageAlert,
    SecurityAlert,
    WebSender,
)
from simplechat.notifications.application.web import WebPolicy
from simplechat.notifications.infrastructure import voip
from simplechat.notifications.infrastructure.apns import APNs
from simplechat.notifications.infrastructure.persistence import (
    CallActivity,
    PushDevice,
    PushJob,
    SqlPushStore,
    VoIPDevice,
    WebPushState,
    lock_registration,
    schedule,
)
from simplechat.notifications.infrastructure.worker import Database, worker
from simplechat.shared.errors import AppError

logger = logging.getLogger(__name__)
COMMANDS = "notification.commands.v1"
IDENTITY = "identity.events.v1"
GROUP = "notifications.v1"

_message = TypeAdapter(MessageAlert)
_membership = TypeAdapter(MembershipAlert)
_security = TypeAdapter(SecurityAlert)


async def _lookup[T](
    service: str, path: str, check: BaseModel, adapter: TypeAdapter[T]
) -> T | None:
    result = await post(service, path, check.model_dump(mode="json"))
    if result is None:
        return None
    try:
        return adapter.validate_python(result)
    except ValidationError:
        # The response may contain private content. Never forward validation details.
        raise AppError(f"{service}_unavailable", 503) from None


class RemoteAccess:
    async def allowed(
        self,
        account_id: UUID,
        session_id: UUID,
        *,
        generation: int | None = None,
        client: Client = "ios",
    ) -> bool:
        body = SessionCheck(
            account_id=account_id, session_id=session_id, generation=generation, client=client
        )
        result = await post("identity", "/internal/push/session", body.model_dump(mode="json"))
        if not isinstance(result, bool):
            raise AppError("identity_unavailable", 503)
        return result

    async def message(
        self, account_id: UUID, message_id: UUID, membership_id: UUID, *, detailed: bool
    ) -> MessageAlert | None:
        body = MessageCheck(
            account_id=account_id,
            message_id=message_id,
            membership_id=membership_id,
            detailed=detailed,
        )
        return await _lookup("chat", "/internal/push/message", body, _message)

    async def membership(
        self, account_id: UUID, membership_id: UUID, seq: int, *, detailed: bool
    ) -> MembershipAlert | None:
        body = MembershipCheck(
            account_id=account_id,
            membership_id=membership_id,
            membership_seq=seq,
            detailed=detailed,
        )
        return await _lookup("chat", "/internal/push/membership", body, _membership)

    async def security(
        self,
        account_id: UUID,
        session_id: UUID,
        event_id: int,
        *,
        detailed: bool,
        client: Client = "ios",
    ) -> SecurityAlert | None:
        body = SecurityCheck(
            account_id=account_id,
            session_id=session_id,
            event_id=event_id,
            detailed=detailed,
            client=client,
        )
        return await _lookup("identity", "/internal/push/security", body, _security)


def store(session: AsyncSession, key: bytes) -> SqlPushStore:
    return SqlPushStore(session, AESGCM(key), RemoteAccess())


class VoIPCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: UUID
    device_secret: str = Field(pattern=r"^[a-f0-9]{64}$", repr=False)


class VoIPRing(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: UUID
    call_id: UUID
    expires_at: AwareDatetime
    exclude_sessions: list[UUID] = Field(max_length=PAGE)
    requested_media: Literal["audio", "video"] = "audio"


def voip_router(database: Database, apns: APNs | None, key: bytes) -> APIRouter:
    router = APIRouter(prefix="/internal/voip")
    access = RemoteAccess()

    @router.post("/verify")
    async def verify(check: VoIPCheck) -> dict[str, UUID]:
        owner = await voip.verify(
            database, access, check.session_id, bytes.fromhex(check.device_secret)
        )
        return {"session_id": check.session_id, "account_id": owner}

    @router.post("/ring", status_code=204)
    async def ring(check: VoIPRing) -> None:
        if apns is not None:
            await voip.ring(
                database,
                access,
                apns,
                AESGCM(key),
                check.account_id,
                check.call_id,
                check.expires_at,
                check.exclude_sessions,
                video=check.requested_media == "video",
            )

    return router


async def handle(
    session: AsyncSession,
    event: Event,
    *,
    policy: WebPolicy = WebPolicy(),
) -> set[Channel]:
    """Run inside the consumer's inbox transaction. Never contact providers inline."""
    data = event.payload
    if event.topic == IDENTITY and event.kind == "session.revoked":
        sid = UUID(data["session_id"])
        await lock_registration(session, sid)
        await session.execute(
            delete(PushDevice).where(
                PushDevice.session_id == sid, PushDevice.account_id == event.key
            )
        )
        await session.execute(
            delete(VoIPDevice).where(
                VoIPDevice.session_id == sid, VoIPDevice.account_id == event.key
            )
        )
        await session.execute(delete(WebPushState).where(WebPushState.session_id == sid))
        await session.execute(delete(CallActivity).where(CallActivity.session_id == sid))
        return set()
    if event.topic == COMMANDS and event.kind == "push.message":
        return await schedule(
            session,
            event.key,
            event.created_at,
            message_id=UUID(data["message_id"]),
            membership_id=UUID(data["membership_id"]),
            allow_web=policy.allows(event.key, event.created_at),
        )
    if event.topic == COMMANDS and event.kind == "push.security":
        return await schedule(
            session,
            event.key,
            event.created_at,
            event_id=int(data["security_event_id"]),
            allow_web=policy.allows(event.key, event.created_at),
        )
    if event.topic == COMMANDS and event.kind == "push.membership":
        return await schedule(
            session,
            event.key,
            event.created_at,
            membership_id=UUID(data["membership_id"]),
            membership_seq=int(data["membership_seq"]),
            allow_web=policy.allows(event.key, event.created_at),
        )
    return set()


async def _accept(
    database: Database, policy: WebPolicy, ready: dict[Channel, asyncio.Event], event: Event
) -> None:
    # Keep hints local to this attempt. A rollback, duplicate inbox marker or
    # event with no eligible devices must never wake a dispatcher.
    queued = await transport.apply_once(database, GROUP, partial(handle, policy=policy), event)
    for channel in queued or ():
        if channel in ready:
            ready[channel].set()


_CLAIM_MESSAGES = text("""
    WITH commands AS (
        SELECT * FROM unnest(CAST(:ids AS uuid[]), CAST(:accounts AS uuid[]))
            AS cmd(id, account)
    ), claimed AS (
        INSERT INTO service_inbox(consumer, event_id)
        SELECT :consumer, id FROM commands
        ON CONFLICT DO NOTHING RETURNING event_id
    )
    SELECT c.id FROM commands c JOIN claimed ON event_id=c.id
    JOIN push_devices d ON d.account_id=c.account
    ORDER BY d.id FOR KEY SHARE OF d
""")


async def _accept_messages(
    database: Database, policy: WebPolicy, ready: dict[Channel, asyncio.Event], events: list[Event]
) -> bool:
    """Claim a burst of message alerts in one transaction, including recipients without devices."""
    if any(e.topic != COMMANDS or e.kind != "push.message" for e in events):
        return False
    ids = [e.event_id for e in events]
    if len(set(ids)) != len(ids):
        return False  # let the ordinary inbox path establish the first occurrence
    # Validate even commands for accounts without devices before committing markers.
    for event in events:
        UUID(event.payload["message_id"])
        UUID(event.payload["membership_id"])
    queued: set[Channel] = set()
    async with database.begin() as session:
        # Acquire device locks for the entire batch in the same order as
        # token registration, even when Kafka delivers accounts in reverse.
        eligible = set(
            await session.scalars(
                _CLAIM_MESSAGES,
                {"consumer": GROUP, "ids": ids, "accounts": [e.key for e in events]},
            )
        )
        for event in events:
            if event.event_id in eligible:
                # schedule still locks and rechecks the device, binding and subscription.
                queued.update(await handle(session, event, policy=policy))
    for channel in queued:
        if channel in ready:
            ready[channel].set()
    return True


async def prune(database: Database) -> None:
    async with database.begin() as db:
        expired_activities = delete(CallActivity).where(CallActivity.expires_at <= func.now())
        await db.execute(
            delete(PushJob)
            .where(PushJob.created_at <= func.now() - timedelta(hours=24))
            .add_cte(expired_activities.cte())
        )
    # Expiry through inactivity does not necessarily generate a revocation.
    await _prune_sessions(database, "ios")
    await _prune_sessions(database, "web")


async def _prune_sessions(database: Database, client: Client) -> None:
    channel = "web" if client == "web" else "apns"
    # A browser can hold only an opt-out revision. iOS can hold only a
    # foreground calling credential. Check both even without a push device.
    extra = WebPushState if client == "web" else VoIPDevice
    cursor: UUID | None = None
    while True:
        alerts = select(PushDevice.session_id).where(PushDevice.channel == channel)
        others = select(extra.session_id)
        if cursor is not None:
            alerts = alerts.where(PushDevice.session_id > cursor)
            others = others.where(extra.session_id > cursor)
        query = alerts.union(others).order_by("session_id").limit(PAGE)
        async with database.begin() as db:
            ids = list(await db.scalars(query))
        if not ids:
            return
        result = await post(
            "identity",
            "/internal/push/inactive",
            {"sessions": list(map(str, ids)), "client": client},
        )
        if not isinstance(result, list):
            raise AppError("identity_unavailable", 503)
        expired = [sid for sid in ids if str(sid) in result]
        if expired:
            async with database.begin() as db:
                await db.execute(
                    delete(PushDevice).where(
                        PushDevice.channel == channel, PushDevice.session_id.in_(expired)
                    )
                )
                await db.execute(delete(extra).where(extra.session_id.in_(expired)))
        cursor = ids[-1]
        if len(ids) < PAGE:
            return


async def _cleanup(database: Database) -> None:
    while True:
        try:
            await prune(database)
        except (AppError, SQLAlchemyError, OSError, TimeoutError):
            logger.warning("Notification cleanup unavailable, retrying on next interval")
        await asyncio.sleep(60)


@asynccontextmanager
async def running(
    database: Database, apns: APNs | None, key: bytes, web: WebSender | None = None
) -> AsyncIterator[None]:
    policy = web.policy if web else WebPolicy()
    ready: dict[Channel, asyncio.Event] = {"apns": asyncio.Event(), "web": asyncio.Event()}
    # One replica can be disabled or temporarily lack its VAPID key during a
    # rollout. Only cancel queued web jobs after *all* replicas have stopped.
    async with asyncio.TaskGroup() as group:
        consumer = group.create_task(
            transport.consume(
                GROUP,
                [COMMANDS, IDENTITY],
                partial(_accept, database, policy, ready),
                batch=partial(_accept_messages, database, policy, ready),
            )
        )
        cleanup = group.create_task(_cleanup(database))
        workers = [
            group.create_task(worker(database, sender, AESGCM(key), RemoteAccess(), signal))
            for sender, signal in ((apns, ready["apns"]), (web, ready["web"]))
            if sender is not None
        ]
        try:
            yield
        finally:
            consumer.cancel()
            cleanup.cancel()
            for task in workers:
                task.cancel()

"""Private HTTP, transactional Kafka publishing and offset-safe consumption."""

import asyncio
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from hmac import compare_digest
from typing import Any
from uuid import UUID

import httpx
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer
from fastapi import Request
from fastapi.encoders import jsonable_encoder
from opentelemetry.trace import SpanKind, StatusCode
from pydantic import TypeAdapter
from sqlalchemy import BigInteger, DateTime, Identity, delete, event, select, text
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import (
    Mapped,
    ORMExecuteState,
    Session,
    UOWTransaction,
    mapped_column,
    sessionmaker,
)

from simplechat.bootstrap import dead_letters
from simplechat.shared import telemetry
from simplechat.shared.database import Base, DeferredOperation
from simplechat.shared.errors import AppError

logger = logging.getLogger(__name__)
type Database = async_sessionmaker[AsyncSession]
_http: httpx.AsyncClient | None = None


_presence_http: httpx.AsyncClient | None = None

# Only the caller and its target receive the credential for a new RPC.
_SCOPED = {
    "/internal/realtime/typing-peer": ("chat", "TYPING_RPC_KEY"),
    "/internal/calls/peers": ("chat", "CALLS_CHAT_RPC_KEY"),
    "/internal/calls/live": ("identity", "CALLS_IDENTITY_RPC_KEY"),
    "/internal/voip/verify": ("notifications", "VOIP_RPC_KEY"),
    "/internal/voip/ring": ("notifications", "VOIP_RPC_KEY"),
    "/internal/web-push/ring": ("notifications", "WEB_CALL_RPC_KEY"),
    "/internal/calls/web-push-claim": ("realtime", "WEB_CALL_RPC_KEY"),
    "/internal/profiles/lookup": ("identity", "PROFILE_RPC_KEY"),
    "/internal/profiles/export": ("identity", "PROFILE_RPC_KEY"),
    "/internal/profiles/snapshot": ("identity", "CHAT_PROFILE_RPC_KEY"),
    "/internal/files/resolve": ("chat", "FILES_RPC_KEY"),
    "/internal/inbox/snapshot": ("chat", "INBOX_RPC_KEY"),
    "/internal/realtime/peers": ("chat", "PRESENCE_RPC_KEY"),
    "/internal/presence/connect": ("presence", "HEARTBEAT_RPC_KEY"),
    "/internal/presence/renew": ("presence", "HEARTBEAT_RPC_KEY"),
    "/internal/presence/disconnect": ("presence", "HEARTBEAT_RPC_KEY"),
}
_CLIENTS = {
    "profile": "PROFILE_RPC_KEY",
    "inbox": "INBOX_IDENTITY_RPC_KEY",
    "file-delivery": "FILES_IDENTITY_RPC_KEY",
    "presence": "PRESENCE_IDENTITY_RPC_KEY",
}
_SHARED = {
    "/internal/resolve": tuple(_CLIENTS.values()),
    "/internal/security-preview": ("INBOX_IDENTITY_RPC_KEY",),
    # Old Realtime may own presence during a rollback.
    "/internal/realtime/peers": ("PRESENCE_RPC_KEY",),
}


def _token(name: str) -> str:
    value = os.environ.get("SIMPLECHAT_" + name, "")
    if len(value) < 32 or not value.isascii():
        raise ValueError(f"Missing or invalid SIMPLECHAT_{name}")
    return value


async def internal_auth(request: Request) -> None:
    values = request.headers.getlist("x-internal-token")
    path = request.scope["path"]
    keys = (
        (_SCOPED[path][1],)
        if path in _SCOPED and path not in _SHARED
        else ("INTERNAL_TOKEN", *_SHARED.get(path, ()))
    )
    if len(values) == 1:
        for name in keys:
            expected = os.getenv("SIMPLECHAT_" + name, "")
            if len(expected) >= 32 and compare_digest(values[0].encode(), expected.encode()):
                return
    raise AppError("forbidden", 403)


@asynccontextmanager
async def http_pool() -> AsyncIterator[None]:
    global _http, _presence_http
    service = os.getenv("SIMPLECHAT_SERVICE", "")
    async with AsyncExitStack() as stack:
        _http = await stack.enter_async_context(
            httpx.AsyncClient(
                headers={"X-Internal-Token": _token(_CLIENTS.get(service, "INTERNAL_TOKEN"))},
                timeout=httpx.Timeout(4, connect=1),
                trust_env=False,
            )
        )
        try:
            if service == "realtime":
                _presence_http = await stack.enter_async_context(
                    httpx.AsyncClient(
                        timeout=httpx.Timeout(2, connect=0.5),
                        limits=httpx.Limits(max_connections=32, max_keepalive_connections=32),
                        trust_env=False,
                    )
                )
            yield
        finally:
            _http = _presence_http = None


# A consume ticket and a session activity update are not safe to repeat.
_READS = {
    "/internal/profiles/lookup",
    "/internal/profiles/export",
    "/internal/profiles/snapshot",
    "/internal/files/resolve",
    "/internal/inbox/snapshot",
    "/internal/profiles",
    "/internal/security-preview",
    "/internal/realtime/active",
    "/internal/realtime/peers",
    "/internal/realtime/readers",
    "/internal/push/session",
    "/internal/push/chat",
    "/internal/push/message",
    "/internal/push/membership",
    "/internal/push/security",
    "/internal/push/inactive",
}


async def post(service: str, path: str, body: dict[str, Any]) -> Any:
    scoped = _SCOPED.get(path)
    client = _presence_http if service == "presence" else _http
    if scoped is not None:
        if service != scoped[0]:
            raise ValueError("Invalid internal destination")
    elif service not in {"identity", "chat"} or not path.startswith("/internal/"):
        raise ValueError("Invalid internal destination")
    if client is None:
        raise RuntimeError("Internal HTTP pool is not running")
    url = os.getenv(f"SIMPLECHAT_{service.upper()}_URL", f"http://{service}:8000")
    retryable = path in _READS or (path == "/internal/resolve" and body.get("activity") is False)
    try:
        async with asyncio.timeout(4):
            for attempt in range(2):
                try:
                    with telemetry.span(
                        "POST " + path,
                        SpanKind.CLIENT,
                        attributes={"server.address": service, "http.request.method": "POST"},
                    ) as current:
                        headers = telemetry.headers()
                        if scoped is not None:
                            headers["X-Internal-Token"] = _token(scoped[1])
                        response = await client.post(
                            url + path, json=jsonable_encoder(body), headers=headers
                        )
                        current.set_attribute("http.response.status_code", response.status_code)
                        if response.status_code >= 500:
                            current.set_status(StatusCode.ERROR)
                    if attempt or not retryable or response.status_code not in {502, 503, 504}:
                        break
                except httpx.TransportError:
                    if attempt or not retryable:
                        raise
                telemetry.metrics.retries.add(1, {"dependency": service})
                await asyncio.sleep(dead_letters.jitter(0.1))
        if response.status_code == 204:
            return None
        if response.status_code in {400, 401, 403, 404, 409, 422}:
            raise AppError(response.json()["code"], response.status_code)
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError, KeyError, TypeError, TimeoutError) as error:
        telemetry.failure("http." + service, error)
        raise AppError("service_unavailable", 503) from None


@dataclass(frozen=True, slots=True)
class Event:
    event_id: UUID
    topic: str
    key: UUID
    kind: str
    payload: dict[str, Any]
    created_at: datetime


_codec = TypeAdapter(Event)
_KINDS = {
    "chat.events.v1": {"chat.changed", "user.changed"},
    "identity.events.v1": {"profile.changed", "session.revoked", "user.changed"},
    "media.commands.v1": {"media.process", "media.copy", "media.delete"},
    "media.events.v1": {"media.deleted", "media.rejected", "media.ready", "media.copied"},
    "notification.commands.v1": {"push.message", "push.security", "push.membership"},
}


def decode_event(topic: str, key: bytes | None, raw: bytes | None) -> Event:
    try:
        event = _codec.validate_json(raw or b"")
    except (ValueError, TypeError):
        raise dead_letters.InvalidRecord("Invalid v1 event") from None
    if (
        event.topic != topic
        or str(event.key).encode() != key
        or event.kind not in _KINDS.get(topic, set())
        or event.created_at.tzinfo is None
    ):
        raise dead_letters.InvalidRecord("Event routing mismatch")
    return event


class Outbox(DeferredOperation, Base):
    __tablename__ = "service_outbox"
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    owner: Mapped[str] = mapped_column(server_default=text("current_user"), index=True)
    event_id: Mapped[UUID] = mapped_column(server_default=text("gen_random_uuid()"), unique=True)
    topic: Mapped[str]
    key: Mapped[UUID]
    kind: Mapped[str]
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("clock_timestamp()")
    )


class Inbox(Base):
    __tablename__ = "service_inbox"
    consumer: Mapped[str] = mapped_column(primary_key=True)
    event_id: Mapped[UUID] = mapped_column(primary_key=True)
    owner: Mapped[str] = mapped_column(server_default=text("current_user"))
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


async def emit(
    session: AsyncSession, topic: str, key: UUID, kind: str, payload: dict[str, Any]
) -> None:
    if not session.in_transaction():
        raise RuntimeError("An event must be recorded in the business transaction")
    await session.execute(insert(Outbox).values(topic=topic, key=key, kind=kind, payload=payload))


async def publish_batch(database: Database, producer: AIOKafkaProducer) -> int:
    # One ordered publisher per service role, including across replicas. No business
    # rows are locked. A crash after the broker ack can replay this batch.
    async with database.begin() as session:
        locked = await session.scalar(
            text("SELECT pg_try_advisory_xact_lock(hashtextextended(current_user::text, 70156))")
        )
        if not locked:
            return 0
        rows = (
            await session.scalars(
                select(Outbox)
                .where(Outbox.owner == text("current_user"))
                .order_by(Outbox.id)
                .limit(100)
            )
        ).all()
        if not rows:
            return 0
        # Enqueue in outbox order so records for a key stay ordered. The producer
        # can now batch by partition. Delete nothing until every delivery succeeds.
        deliveries: list[asyncio.Future[Any]] = []
        async with asyncio.timeout(10):
            with ExitStack() as spans:
                try:
                    for row in rows:
                        event = Event(
                            row.event_id, row.topic, row.key, row.kind, row.payload, row.created_at
                        )
                        spans.enter_context(
                            telemetry.span(
                                "kafka.publish",
                                SpanKind.PRODUCER,
                                source=row.traceparent or "",
                                linked=True,
                                attributes={
                                    "messaging.system": "kafka",
                                    "messaging.destination.name": row.topic,
                                },
                            )
                        )
                        deliveries.append(
                            await producer.send(
                                row.topic,
                                _codec.dump_json(event),
                                key=str(row.key).encode(),
                                headers=[(k, v.encode()) for k, v in telemetry.headers().items()],
                            )
                        )
                    await asyncio.gather(*deliveries)
                except BaseException:
                    # Even a synchronous enqueue failure may leave earlier sends in flight.
                    for future in deliveries:
                        if not future.cancel() and not future.cancelled():
                            future.exception()
                    raise
        for row in rows:
            telemetry.metrics.events.add(1, {"operation": "publish", "topic": row.topic})
        await session.execute(delete(Outbox).where(Outbox.id.in_([r.id for r in rows])))
        return len(rows)


def _brokers() -> str:
    return os.environ["SIMPLECHAT_KAFKA_BOOTSTRAP_SERVERS"]


def _outbox_wakeup(database: Database) -> asyncio.Event:
    """Wake only this role's publisher after a local write becomes visible."""
    ready = asyncio.Event()
    sessions = sessionmaker()

    # Both explicit inserts and trigger-generated events (e.g. media status
    # updates) matter. Neither reads nor the publisher's DELETE wake it again.
    @event.listens_for(sessions, "do_orm_execute")
    def statement(state: ORMExecuteState) -> None:
        if state.is_insert or state.is_update:
            state.session.info["outbox_pending"] = True

    @event.listens_for(sessions, "after_flush")
    def flushed(session: Session, _: UOWTransaction) -> None:
        if session.new or session.dirty:
            session.info["outbox_pending"] = True

    @event.listens_for(sessions, "after_commit")
    def committed(session: Session) -> None:
        if not session.in_nested_transaction() and session.info.pop("outbox_pending", False):
            ready.set()

    @event.listens_for(sessions, "after_rollback")
    def rolled_back(session: Session) -> None:
        if not session.in_nested_transaction():
            session.info.pop("outbox_pending", None)

    database.configure(sync_session_class=sessions)
    return ready


async def publish(database: Database) -> None:
    ready = _outbox_wakeup(database)
    delay = 1
    while True:
        try:
            producer = AIOKafkaProducer(
                bootstrap_servers=_brokers(), enable_idempotence=True, request_timeout_ms=5000
            )
            async with AsyncExitStack() as stack:
                stack.push_async_callback(producer.stop)
                await producer.start()
                while True:
                    # A commit during the SELECT must survive until the next check.
                    ready.clear()
                    count = await publish_batch(database, producer)
                    delay = 1
                    if not count:
                        # Reconcile other replicas, raw SQL and missed hints.
                        try:
                            async with asyncio.timeout(0.5):
                                await ready.wait()
                        except TimeoutError:
                            pass
        except Exception as error:
            telemetry.failure("kafka.publish", error)
            logger.warning("Outbox publication failed (%s), retrying", type(error).__name__)
            await asyncio.sleep(dead_letters.jitter(delay))
            delay = min(delay * 2, 15)


async def _deliver(
    message: Any,
    group: str,
    handler: Callable[[Event], Awaitable[None]],
    dlq: dead_letters.Quarantine,
) -> None:
    raw = dict(message.headers).get("traceparent") or b""
    source = raw.decode("ascii", errors="replace") if len(raw) == 55 else None

    async def accept() -> None:
        await handler(decode_event(message.topic, message.key, message.value))
        telemetry.metrics.events.add(
            1, {"operation": "consume", "topic": message.topic, "group": group}
        )

    with telemetry.span(
        "kafka.process",
        SpanKind.CONSUMER,
        source=source,
        linked=True,
        attributes={
            "messaging.system": "kafka",
            "messaging.destination.name": message.topic,
            "messaging.consumer.group.name": group,
        },
    ):
        await dead_letters.dispatch(message, accept, dlq)


async def consume(
    group: str,
    topics: list[str],
    handler: Callable[[Event], Awaitable[None]],
    *,
    started: asyncio.Event | None = None,
) -> None:
    delay = 1
    while True:
        try:
            consumer = AIOKafkaConsumer(
                *topics,
                bootstrap_servers=_brokers(),
                group_id=group,
                enable_auto_commit=False,
                auto_offset_reset="earliest",
                isolation_level="read_committed",
            )
            async with AsyncExitStack() as stack:
                stack.push_async_callback(consumer.stop)
                dlq = dead_letters.Quarantine(group, _brokers(), stack)
                await consumer.start()
                if started is not None:
                    started.set()
                while True:
                    batches = await consumer.getmany(timeout_ms=1000, max_records=100)
                    for partition, records in batches.items():
                        if not records:
                            continue
                        for message in records:
                            await _deliver(message, group, handler, dlq)
                        # Only acknowledge a contiguous, fully applied partition batch.
                        await consumer.commit({partition: records[-1].offset + 1})
                        delay = 1
        except Exception as error:
            telemetry.failure("kafka.process", error)
            # Rejoin from the last committed offset. Never log the record or a token.
            logger.warning("Consumer %s interrupted (%s), retrying", group, type(error).__name__)
            await asyncio.sleep(dead_letters.jitter(delay))
            delay = min(delay * 2, 15)


type Handler = Callable[[AsyncSession, Event], Awaitable[None]]


async def apply_once(database: Database, group: str, handler: Handler, event: Event) -> None:
    async with database.begin() as session:
        claimed = await session.scalar(
            insert(Inbox)
            .values(consumer=group, event_id=event.event_id)
            .on_conflict_do_nothing()
            .returning(Inbox.event_id)
        )
        if claimed:
            await handler(session, event)


async def consume_once(database: Database, group: str, topics: list[str], handler: Handler) -> None:
    async def accept(event: Event) -> None:
        await apply_once(database, group, handler, event)

    await consume(group, topics, accept)

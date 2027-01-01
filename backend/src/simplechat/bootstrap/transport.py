"""Private HTTP, transactional Kafka publishing and offset-safe consumption."""

import asyncio
import logging
import os
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from hmac import compare_digest
from itertools import chain
from typing import Any, cast
from urllib.parse import urlsplit
from uuid import UUID

import asyncpg
import httpx
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer
from fastapi import Request
from fastapi.encoders import jsonable_encoder
from opentelemetry.trace import NoOpTracer, SpanKind, StatusCode
from pydantic import TypeAdapter
from sqlalchemy import BigInteger, DateTime, Identity, Table, bindparam, delete, event, select, text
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

from simplechat.bootstrap import dead_letters, inbox_metrics
from simplechat.shared import telemetry
from simplechat.shared.database import Base, DeferredOperation
from simplechat.shared.errors import AppError

logger = logging.getLogger(__name__)
type Database = async_sessionmaker[AsyncSession]
_http: httpx.AsyncClient | None = None


_presence_http: httpx.AsyncClient | None = None

# Only the caller and its target receive the credential for a new RPC.
_SCOPED: dict[str, tuple[str | tuple[str, ...], str]] = {
    "/internal/resolve-inbox": (("identity", "session"), "SESSION_INBOX_RPC_KEY"),
    "/internal/realtime/typing-peer": ("chat", "TYPING_RPC_KEY"),
    "/internal/calls/peers": ("chat", "CALLS_CHAT_RPC_KEY"),
    "/internal/calls/group-rights": ("chat", "CALLS_CHAT_RPC_KEY"),
    "/internal/calls/group-live": ("identity", "CALLS_IDENTITY_RPC_KEY"),
    "/internal/calls/group-invite": ("notifications", "WEB_CALL_RPC_KEY"),
    "/internal/calls/group-verify": ("calls", "WEB_CALL_RPC_KEY"),
    "/internal/calls/activity-verify": ("calls", "WEB_CALL_RPC_KEY"),
    "/internal/calls/activity-changed": ("notifications", "WEB_CALL_RPC_KEY"),
    "/internal/calls/live": ("identity", "CALLS_IDENTITY_RPC_KEY"),
    "/internal/voip/verify": ("notifications", "VOIP_RPC_KEY"),
    "/internal/voip/ring": ("notifications", "VOIP_RPC_KEY"),
    "/internal/web-push/ring": ("notifications", "WEB_CALL_RPC_KEY"),
    "/internal/calls/web-push-claim": ("calls", "WEB_CALL_RPC_KEY"),
    "/internal/profiles/lookup": ("identity", "PROFILE_RPC_KEY"),
    "/internal/profiles/export": ("identity", "PROFILE_RPC_KEY"),
    "/internal/profiles/snapshot": ("identity", "CHAT_PROFILE_RPC_KEY"),
    "/internal/files/resolve": ("chat", "FILES_RPC_KEY"),
    "/internal/transcription/claim": ("chat", "TRANSCRIPTION_RPC_KEY"),
    "/internal/transcription/renew": ("chat", "TRANSCRIPTION_RPC_KEY"),
    "/internal/transcription/finish": ("chat", "TRANSCRIPTION_RPC_KEY"),
    "/internal/transcription/resolve": ("chat", "TRANSCRIPTION_RESOLVE_RPC_KEY"),
    "/internal/inbox/snapshot": (("chat", "chat-read"), "INBOX_RPC_KEY"),
    "/internal/inbox/snapshot-v2": (("chat", "chat-read"), "INBOX_RPC_KEY"),
    "/internal/realtime/peers": ("chat", "PRESENCE_RPC_KEY"),
    "/internal/presence/connect": ("presence", "HEARTBEAT_RPC_KEY"),
    "/internal/presence/renew": ("presence", "HEARTBEAT_RPC_KEY"),
    "/internal/presence/disconnect": ("presence", "HEARTBEAT_RPC_KEY"),
}
_CLIENTS = {
    "calls": "CALLS_IDENTITY_RPC_KEY",
}
_SHARED = {
    "/internal/push/session": ("CALLS_IDENTITY_RPC_KEY",),
    "/internal/resolve": (
        *_CLIENTS.values(),
        "PRESENCE_IDENTITY_RPC_KEY",
        "INBOX_IDENTITY_RPC_KEY",
        "PROFILE_RPC_KEY",
        "FILES_IDENTITY_RPC_KEY",
        "CHAT_READ_IDENTITY_RPC_KEY",
        "CHAT_WRITE_IDENTITY_RPC_KEY",
    ),
    "/internal/security-preview": ("INBOX_IDENTITY_RPC_KEY",),
    # Old Realtime may own presence during a rollback.
    "/internal/realtime/peers": ("PRESENCE_RPC_KEY",),
}


def _token(name: str) -> str:
    value = os.environ.get("SIMPLECHAT_" + name, "")
    if len(value) < 32 or not value.isascii():
        raise ValueError(f"Missing or invalid SIMPLECHAT_{name}")
    return value


def configure_transcription() -> None:
    jobs = _token("TRANSCRIPTION_RPC_KEY")
    files = _token("TRANSCRIPTION_RESOLVE_RPC_KEY")
    own = {"SIMPLECHAT_TRANSCRIPTION_RPC_KEY", "SIMPLECHAT_TRANSCRIPTION_RESOLVE_RPC_KEY"}
    reserved = {
        val
        for key, val in os.environ.items()
        if key.startswith("SIMPLECHAT_")
        and (key.endswith("_RPC_KEY") or key == "SIMPLECHAT_INTERNAL_TOKEN")
        and key not in own
    }
    if (
        jobs == files
        or jobs in reserved
        or files in reserved
        or any(not key.isprintable() or " " in key for key in (jobs, files))
    ):
        raise ValueError("Voice transcription requires dedicated RPC credentials")


def session_owner() -> str:
    owner = os.getenv("SIMPLECHAT_SESSION_OWNER", "identity")
    if owner not in ("identity", "session"):
        raise ValueError("Invalid SIMPLECHAT_SESSION_OWNER")
    return owner


def _session_key(name: str) -> None:
    key = _token(name)
    if (
        not key.isprintable()
        or " " in key
        or any(
            key == os.getenv("SIMPLECHAT_" + legacy)
            for legacy in ("INTERNAL_TOKEN", "INBOX_RPC_KEY", *_SHARED["/internal/resolve"])
        )
    ):
        raise ValueError(f"SIMPLECHAT_{name} must be a dedicated Session credential")


def configure_sessions(service: str) -> None:
    """Validate the credentials for Session clients and Identity's Inbox endpoint."""
    if service == "identity" and os.getenv("SIMPLECHAT_SESSION_INBOX_RPC_KEY"):
        _session_key("SESSION_INBOX_RPC_KEY")
    if service in {"chat", "calls"} and session_owner() == "session":
        _session_key("SESSION_RPC_KEY")
        origin = os.getenv("SIMPLECHAT_SESSION_URL", "http://session:8000")
        url = urlsplit(origin)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username is not None
            or origin != f"{url.scheme}://{url.netloc}"
        ):
            raise ValueError("SIMPLECHAT_SESSION_URL must be an HTTP origin without a path")


async def internal_auth(request: Request) -> None:
    values = request.headers.getlist("x-internal-token")
    path = request.scope["path"]
    keys: tuple[str, ...]
    if path == "/internal/profiles/snapshot":
        # This scoped operation has two clients. The general service token
        # remains invalid, unlike legacy operations in _SHARED.
        keys = (_SCOPED[path][1], "CHAT_WRITE_PROFILE_RPC_KEY")
    elif path in _SCOPED and path not in _SHARED:
        keys = (_SCOPED[path][1],)
    else:
        keys = ("INTERNAL_TOKEN", *_SHARED.get(path, ()))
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
    "/internal/inbox/snapshot",
    "/internal/inbox/snapshot-v2",
    "/internal/profiles",
    "/internal/security-preview",
    "/internal/realtime/active",
    "/internal/realtime/peers",
    "/internal/realtime/readers",
    "/internal/push/session",
}


async def post(service: str, path: str, body: dict[str, Any]) -> Any:
    scoped = _SCOPED.get(path)
    client = _presence_http if service == "presence" else _http
    session_rpc = path in ("/internal/resolve", "/internal/resolve-inbox")
    if session_rpc:
        if service not in {"identity", "session"}:
            raise ValueError("Invalid internal destination")
        # A caller only receives its own key. Legacy resolve on Identity
        # still uses the default credential of the HTTP client.
        if service == "session" or path == "/internal/resolve-inbox":
            scoped = (service, "SESSION_RPC_KEY")
    elif scoped is not None:
        targets = (scoped[0],) if isinstance(scoped[0], str) else scoped[0]
        if service not in targets:
            raise ValueError("Invalid internal destination")
    elif service not in {"identity", "chat"} or not path.startswith("/internal/"):
        raise ValueError("Invalid internal destination")
    if client is None:
        raise RuntimeError("Internal HTTP pool is not running")
    key = service.upper().replace("-", "_")
    url = os.getenv(f"SIMPLECHAT_{key}_URL", f"http://{service}:8000")
    retryable = path in _READS or (session_rpc and body.get("activity") is False)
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
                        if inbox_metrics.enabled:
                            response = await inbox_metrics.request(
                                client, url, path, body, headers, attempt
                            )
                        else:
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


_BATCH_LIMIT = 100
# The publisher only reads these values. No tracked objects are needed.
_PENDING = (
    select(Outbox.__table__)
    .where(Outbox.owner == text("current_user"))
    .order_by(Outbox.id)
    .limit(_BATCH_LIMIT)
)
_ACK = delete(cast(Table, Outbox.__table__)).where(
    Outbox.id.in_(bindparam("published", expanding=True))
)


async def publish_batch(database: Database, producer: AIOKafkaProducer) -> int:
    # One ordered publisher per service role, including across replicas. No business
    # rows are locked. A crash after the broker ack can replay this batch.
    async with database.begin() as session:
        locked = await session.scalar(
            text(
                "SELECT CASE WHEN EXISTS (SELECT 1 FROM service_outbox WHERE owner=current_user) "
                "THEN pg_try_advisory_xact_lock(hashtextextended(current_user::text, 70156)) END"
            )
        )
        if not locked:
            telemetry.metrics.queue_checks.add(
                1, {"queue": "outbox", "result": "empty" if locked is None else "busy"}
            )
            return 0
        # Read a fresh snapshot after locking in case a previous publisher just committed.
        rows = (await session.execute(_PENDING)).all()
        telemetry.metrics.queue_checks.add(
            1, {"queue": "outbox", "result": "claimed" if rows else "empty"}
        )
        if not rows:
            return 0
        # Record the oldest event in the batch, without per-message overhead.
        telemetry.metrics.queue_wait.record(
            max(0.0, (datetime.now(UTC) - rows[0].created_at).total_seconds()), {"queue": "outbox"}
        )
        # Enqueue in outbox order so records for a key stay ordered. The producer
        # can now batch by partition. Delete nothing until every delivery succeeds.
        deliveries: list[asyncio.Future[Any]] = []
        tracing = not isinstance(telemetry.tracer, NoOpTracer)
        async with asyncio.timeout(10):
            with ExitStack() as spans:
                try:
                    for row in rows:
                        event = Event(
                            row.event_id, row.topic, row.key, row.kind, row.payload, row.created_at
                        )
                        # The writer may have had tracing enabled even if this
                        # publisher has since restarted with tracing disabled.
                        with_trace = tracing or bool(row.traceparent)
                        if with_trace:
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
                                headers=[(k, v.encode()) for k, v in telemetry.headers().items()]
                                if with_trace
                                else [],
                            )
                        )
                    await asyncio.gather(*deliveries)
                except BaseException:
                    # Even a synchronous enqueue failure may leave earlier sends in flight.
                    for future in deliveries:
                        if not future.cancel() and not future.cancelled():
                            future.exception()
                    raise
        for topic, count in Counter(row.topic for row in rows).items():
            telemetry.metrics.events.add(count, {"operation": "publish", "topic": topic})
        await session.execute(_ACK, {"published": [r.id for r in rows]})
        return len(rows)


def _brokers() -> str:
    return os.environ["SIMPLECHAT_KAFKA_BOOTSTRAP_SERVERS"]


def _outbox_wakeup(database: Database) -> asyncio.Event:
    """Wake only this role's publisher after a local write becomes visible."""
    ready = asyncio.Event()
    sessions = sessionmaker()

    # Both explicit inserts and trigger-generated events (e.g. media status
    # updates) matter. Inbox deduplication and Media leases have no outbox
    # triggers. Any explicit emit in the same transaction still wakes us.
    silent = {"service_inbox", "media_jobs", "voice_transcriptions"}

    @event.listens_for(sessions, "do_orm_execute")
    def statement(state: ORMExecuteState) -> None:
        if state.is_insert or state.is_update:
            mapper = state.bind_mapper
            if mapper is not None and getattr(mapper.class_, "__tablename__", None) in silent:
                return
            state.session.info["outbox_pending"] = True

    @event.listens_for(sessions, "after_flush")
    def flushed(session: Session, _: UOWTransaction) -> None:
        if any(
            getattr(row, "__tablename__", None) not in silent
            for row in chain(session.new, session.dirty)
        ):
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


async def _listen_chat_write(
    url: str, ready: asyncio.Event, voice: asyncio.Event | None = None
) -> None:
    """Translate Go commit hints to the publisher's local wakeup event."""
    dsn = url.replace("postgresql+asyncpg://", "postgresql://", 1)
    delay = 1
    while True:
        closed = asyncio.Event()
        try:
            conn = await asyncpg.connect(
                dsn, timeout=5, server_settings={"application_name": "chat-write-listener"}
            )
            try:
                conn.add_termination_listener(lambda _, event=closed: event.set())
                await conn.add_listener("chat_write_outbox", lambda *_: ready.set())
                if voice is not None:
                    await conn.add_listener("voice_transcription", lambda *_: voice.set())
                    voice.set()
                # Check immediately for commits missed during (re)connection.
                ready.set()
                delay = 1
                await closed.wait()
            finally:
                conn.terminate()
        except Exception as error:
            # The normal 500 ms poll remains active while LISTEN is unavailable.
            telemetry.failure("chat.outbox.listen", error)
            logger.warning("Chat outbox listener failed (%s), retrying", type(error).__name__)
        await asyncio.sleep(dead_letters.jitter(delay))
        delay = min(delay * 2, 15)


async def publish(
    database: Database, listen_url: str | None = None, voice: asyncio.Event | None = None
) -> None:
    ready = _outbox_wakeup(database)
    if listen_url is None:
        await _publish(database, ready)
        return
    async with asyncio.TaskGroup() as group:
        group.create_task(_listen_chat_write(listen_url, ready, voice))
        group.create_task(_publish(database, ready))


async def _publish(database: Database, ready: asyncio.Event) -> None:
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
                    # A short batch already exhausted the snapshot. A concurrent
                    # local commit has set ready and will resume us immediately.
                    if count < _BATCH_LIMIT:
                        # Reconcile other replicas, raw SQL and missed hints.
                        try:
                            async with asyncio.timeout(0.5):
                                await ready.wait()
                        except TimeoutError:
                            source = "timer"
                        else:
                            source = "signal"
                        telemetry.metrics.queue_wakes.add(1, {"queue": "outbox", "source": source})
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


def _fetch_wait_ms() -> int:
    value = os.getenv("SIMPLECHAT_KAFKA_FETCH_WAIT_MS", "500")
    if value not in {"500", "1000", "2000"}:
        raise ValueError("SIMPLECHAT_KAFKA_FETCH_WAIT_MS must be 500, 1000 or 2000")
    return int(value)


type BatchHandler = Callable[[list[Event]], Awaitable[bool]]


async def _try_batch(records: list[Any], group: str, handler: BatchHandler) -> bool:
    """Apply a whole partition fragment atomically or retain per-record retry and DLQ."""
    budget = asyncio.timeout(10)
    try:
        events = [decode_event(r.topic, r.key, r.value) for r in records]
        async with budget:
            if not await handler(events):
                return False
    except Exception as error:
        # A large batch may time out even when every individual command fits.
        # After rollback, give each record its own budget to ensure progress.
        if budget.expired():
            return False
        if dead_letters.unavailable(error):
            raise
        # A malformed record must not quarantine its valid neighbours.
        return False
    telemetry.metrics.events.add(
        len(records), {"operation": "consume", "topic": records[0].topic, "group": group}
    )
    return True


async def consume(
    group: str,
    topics: list[str],
    handler: Callable[[Event], Awaitable[None]],
    *,
    started: asyncio.Event | None = None,
    batch: BatchHandler | None = None,
) -> None:
    fetch_wait = _fetch_wait_ms()
    delay = 1
    while True:
        try:
            consumer = AIOKafkaConsumer(
                *topics,
                bootstrap_servers=_brokers(),
                group_id=group,
                fetch_min_bytes=1,
                fetch_max_wait_ms=fetch_wait,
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
                    telemetry.metrics.consumer_polls.add(
                        1, {"group": group, "result": "records" if batches else "empty"}
                    )
                    for partition, records in batches.items():
                        if not records:
                            continue
                        # When tracing, keep the individual span and traceparent
                        # for every job created in the consumer transaction.
                        if not (
                            batch is not None
                            and len(records) > 1
                            and isinstance(telemetry.tracer, NoOpTracer)
                            and not any(record.headers for record in records)
                            and await _try_batch(records, group, batch)
                        ):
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


type Handler[T = object] = Callable[[AsyncSession, Event], Awaitable[T]]


async def apply_once[T](
    database: Database, group: str, handler: Handler[T], event: Event
) -> T | None:
    """Expose the handler result only after the inbox and its changes have committed."""
    async with database.begin() as session:
        claimed = await session.scalar(
            insert(Inbox)
            .values(consumer=group, event_id=event.event_id)
            .on_conflict_do_nothing()
            .returning(Inbox.event_id)
        )
        if claimed:
            return await handler(session, event)
    return None


async def consume_once(database: Database, group: str, topics: list[str], handler: Handler) -> None:
    async def accept(event: Event) -> None:
        await apply_once(database, group, handler, event)

    await consume(group, topics, accept)

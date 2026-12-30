"""Entrypoint mounted only on disposable containers by inbox.py --diagnostics."""

import asyncio
import json
import re
import signal
from collections import Counter
from contextlib import ExitStack, asynccontextmanager
from contextvars import ContextVar
from functools import wraps
from time import monotonic
from unittest.mock import patch

import httpx
from httpcore._async.connection_pool import AsyncPoolRequest

# No payloads, SQL text, parameters, user identifiers or frame locals are collected.
# The same random header links the generator's attempt to its internal requests.
_current = ContextVar("probe", default=None)
_traces = {}
_cpu = Counter()
_admission = []
_trace_pattern = re.compile(b"[0-9a-f]{32}")
_acquire = AsyncPoolRequest.wait_for_connection
_send = httpx.AsyncClient.send


async def acquire(self, timeout=None):  # noqa: ASYNC109 - match httpcore's keyword argument
    trace = self.request.extensions.get("trace")
    if self.connection is not None or trace is None:
        return await _acquire(self, timeout)
    start = monotonic()
    try:
        return await _acquire(self, timeout)
    finally:
        # Includes scheduling until this coroutine resumes, also on cancellation.
        await trace("pool.wait", {"seconds": monotonic() - start})


async def send(self, request, **kwargs):
    """Mark the last network event even if the outer deadline cancels this attempt."""
    ctx = _current.get()
    trace = request.extensions.get("trace")
    if not ctx or not trace:
        return await _send(self, request, **kwargs)
    if ctx["id"]:
        request.headers["X-Load-Trace"] = ctx["id"]
    rpc = {
        "/internal/resolve": "resolve",
        "/internal/security-preview": "system",
        "/internal/inbox/snapshot": "list",
        "/internal/inbox/snapshot-v2": "list",
    }.get(request.url.path, "other")
    last = "before_io"

    async def events(event, info):
        nonlocal last
        last = event
        await trace(event, info)

    request.extensions["trace"] = events
    try:
        response = await _send(self, request, **kwargs)
    except asyncio.CancelledError:
        ctx["last"] = f"{rpc}.cancelled.{last}"
        raise
    except httpx.TransportError as error:
        ctx["last"] = f"{rpc}.{type(error).__name__}.{last}"
        raise
    ctx["last"] = f"{rpc}.{response.status_code}"
    return response


def route_name(method, path):
    if path == "/internal/resolve":
        return "session"
    if path in ("/internal/inbox/snapshot", "/internal/inbox/snapshot-v2"):
        return "snapshot"
    if path == "/v1/chats":
        return "list"
    if path.startswith("/v1/chats/"):
        return {
            ("POST", "messages"): "write",
            ("GET", "messages"): "history",
            ("GET", "context"): "context",
            ("GET", "events"): "events",
            ("POST", "forward-origins"): "origins",
        }.get((method, path.rsplit("/", 1)[-1]), "other")
    return "other"


def timing_app(app, record):
    async def measured(scope, receive, send):
        if scope["type"] != "http":
            return await app(scope, receive, send)
        route = route_name(scope["method"], scope["path"])
        trace = next(
            (
                v.decode()
                for k, v in scope["headers"]
                if k == b"x-load-trace" and _trace_pattern.fullmatch(v)
            ),
            None,
        )
        start = monotonic()
        ctx = {"route": route, "id": trace, "stage": "entry", "last": "entry", "start": start}
        token = _current.set(ctx)

        async def respond(message):
            if message["type"] == "http.response.start":
                now = monotonic()
                status = message["status"]
                if trace:
                    # The same public request can make multiple internal calls.
                    step = f"{status} {ctx['last']}"
                    _traces[trace] = f"{_traces[trace]} + {step}" if trace in _traces else step
                if route != "other":
                    record(f"{route}.http.{status}", now - start)
                    if "render" in ctx:
                        record(f"{route}.render", now - ctx["render"])
            await send(message)

        try:
            return await app(scope, receive, respond)
        finally:
            _current.reset(token)

    return measured


def cpu_sample(_signum, frame):
    # SIGPROF ticks in process CPU time. Python can deliver a tick late after
    # native code returns. Use these samples for ranking, not precise billing.
    ctx = _current.get()
    stage = f"{ctx['route']}.{ctx['stage']}" if ctx else "background"
    stack = []
    while frame and len(stack) < 3:
        code = frame.f_code
        source = code.co_filename.rsplit("/", 2)
        stack.append("/".join(source[-2:]) + "." + code.co_name)
        frame = frame.f_back
    _cpu[stage + " " + " <- ".join(stack)] += 1


async def sample():
    from simplechat.bootstrap import inbox_metrics as metrics

    lag = []
    flushed = monotonic()
    while True:
        start = monotonic()
        await asyncio.sleep(0.1)
        now = monotonic()
        seconds = max(0, now - start - 0.1)
        lag.append(round(seconds, 7))
        metrics.record("loop_lag", seconds)
        if now - flushed >= 1:
            # One atomic file preserves consistency across counters and trace IDs.
            data = metrics._values | {
                "_lag": lag,
                "_traces": _traces,
                "_cpu": _cpu.copy(),
                "_admission": _admission,
            }
            await asyncio.to_thread(metrics._write, json.dumps(data))
            flushed = now


def instrument(stack):
    from aiokafka import AIOKafkaProducer
    from simplechat.bootstrap import inbox_metrics as metrics
    from simplechat.bootstrap import transport
    from simplechat.bootstrap.directory import RemoteSessions
    from simplechat.bootstrap.forwarding import ForwardStore
    from simplechat.bootstrap.inbox import InboxService
    from simplechat.bootstrap.journal import ServiceJournal
    from simplechat.bootstrap.limits import SendAdmission
    from simplechat.conversations.application.use_cases import ConversationService
    from simplechat.conversations.infrastructure.persistence.repository import (
        SqlConversationRepository,
    )
    from simplechat.identity.application.use_cases.sessions import SessionService
    from simplechat.identity.infrastructure.persistence.sessions import SqlSessionStore
    from simplechat.messaging.application.use_cases import MessagingService
    from simplechat.messaging.infrastructure.persistence.repository import SqlMessageStore
    from sqlalchemy.ext.asyncio import AsyncSession, AsyncSessionTransaction
    from sqlalchemy.pool import Pool

    record = metrics.record

    def replace(obj, name, fn):
        stack.enter_context(patch.object(obj, name, fn))

    # Keep FastAPI's generator dependency and its release point unchanged.
    # There is one gate and one event loop in a diagnostic Chat process.
    enter = asynccontextmanager(SendAdmission.enter)
    active = 0

    @wraps(SendAdmission.enter)
    async def admission(gate):
        nonlocal active
        start = monotonic()
        ctx = _current.get()
        if ctx:
            ctx["stage"] = "admission"
        waiting = gate.waiting + int(gate.slots.locked())
        entered = False
        try:
            async with enter(gate):
                entered = True
                active += 1
                _admission.append((round(monotonic() - start, 7), active, waiting))
                if ctx:
                    ctx["stage"] = ctx["last"] = "admitted"
                try:
                    yield
                finally:
                    active -= 1
        finally:
            if not entered:
                _admission.append((round(monotonic() - start, 7), 0, gate.waiting))
                if ctx:
                    ctx["last"] = "admission.rejected"

    replace(SendAdmission, "enter", admission)

    # Additional timings are nested. The SQL intervals include time until the
    # waiting task gets scheduled again, rather than just server execution time.
    def measure(obj, name, stage):
        original = getattr(obj, name)

        @wraps(original)
        async def measured(*args, **kwargs):
            ctx = _current.get()
            if not ctx or ctx["route"] == "other":
                return await original(*args, **kwargs)
            route = ctx["route"]
            if stage == "commit" and args[1] is not None:
                return await original(*args, **kwargs)
            previous = ctx["stage"]
            ctx["stage"] = stage
            start = monotonic()
            if stage in ("handler", "validate"):
                record(f"{route}.dependencies", start - ctx["start"])
            try:
                result = await original(*args, **kwargs)
                ctx["last"] = stage
                return result
            finally:
                end = monotonic()
                record(f"{route}.{stage}", end - start)
                ctx["stage"] = previous
                if stage in ("handler", "validate"):
                    ctx["render"] = end
                if stage == "enqueue":
                    ctx["enqueued"] = end

        replace(obj, name, measured)

    for obj, name, stage in (
        (RemoteSessions, "resolve", "resolve"),
        (InboxService, "chat_list", "handler"),
        (ConversationService, "snapshot", "handler"),
        (ConversationService, "snapshot_v2", "handler"),
        (MessagingService, "send", "handler"),
        (MessagingService, "history", "handler"),
        (MessagingService, "context", "handler"),
        (MessagingService, "events", "handler"),
        (MessagingService, "origins", "handler"),
        (SqlConversationRepository, "access", "access"),
        (ForwardStore, "reserve", "reserve"),
        (SqlMessageStore, "find", "find"),
        (SqlConversationRepository, "advance", "advance"),
        (SqlMessageStore, "add", "insert"),
        (ServiceJournal, "append", "journal"),
        (MessagingService, "_views", "views"),
        (AsyncSession, "flush", "flush"),
        (AsyncSessionTransaction, "__aexit__", "commit"),
        (SessionService, "resolve", "validate"),
        (SqlSessionStore, "access", "lookup"),
        (SqlSessionStore, "touch", "touch"),
        (AIOKafkaProducer, "send", "enqueue"),
    ):
        measure(obj, name, stage)
    if hasattr(SqlConversationRepository, "reveal"):
        # Older revisions ran reveal separately from the sequence update.
        measure(SqlConversationRepository, "reveal", "reveal")

    connect = Pool.connect
    before, after = metrics._before_sql, metrics._after_sql

    def checkout(pool):
        start = monotonic()
        try:
            return connect(pool)
        finally:
            ctx = _current.get()
            if ctx and ctx["route"] != "other":
                record(ctx["route"] + ".acquire", monotonic() - start)

    def before_sql(*args):
        before(*args)
        ctx = _current.get()
        if ctx and ctx["route"] != "other":
            ctx["sql"] = monotonic()
            if "enqueued" in ctx:
                # The delete follows gather() and closing producer spans.
                record("publish.ack_and_cleanup", ctx["sql"] - ctx.pop("enqueued"))
                ctx["stage"] = "delete"

    def after_sql(*args):
        after(*args)
        ctx = _current.get()
        if ctx and "sql" in ctx:
            elapsed = monotonic() - ctx.pop("sql")
            record(ctx["route"] + ".sql", elapsed)
            stage = "select" if ctx["stage"] == "batch" else ctx["stage"]
            record(f"{ctx['route']}.{stage}.sql", elapsed)

    batch = transport.publish_batch
    encode = transport._codec.dump_json

    async def publish(database, producer):
        token = _current.set({"route": "publish", "stage": "batch", "id": None})
        start = monotonic()
        try:
            count = await batch(database, producer)
            if count:
                record("publish.batch", monotonic() - start)
                record("publish.rows", count)
            return count
        finally:
            _current.reset(token)

    def dump(*args, **kwargs):
        start = monotonic()
        try:
            return encode(*args, **kwargs)
        finally:
            record("publish.encode", monotonic() - start)

    replace(AsyncPoolRequest, "wait_for_connection", acquire)
    replace(httpx.AsyncClient, "send", send)
    replace(Pool, "connect", checkout)
    replace(metrics, "_before_sql", before_sql)
    replace(metrics, "_after_sql", after_sql)
    replace(metrics, "_sample", sample)
    replace(transport, "publish_batch", publish)
    replace(transport._codec, "dump_json", dump)


if __name__ == "__main__":
    import uvicorn
    from simplechat.bootstrap import inbox_metrics
    from simplechat.main import create_service

    with ExitStack() as stack:
        instrument(stack)
        app = timing_app(create_service(), inbox_metrics.record)
        signal.signal(signal.SIGPROF, cpu_sample)
        signal.setitimer(signal.ITIMER_PROF, 0.01, 0.01)
        stack.callback(signal.setitimer, signal.ITIMER_PROF, 0)
        uvicorn.run(app, host="0.0.0.0", port=8000, access_log=False)

"""Entrypoint mounted only on disposable containers by inbox.py --diagnostics."""

import asyncio
import json
import re
import signal
from collections import Counter, OrderedDict
from contextlib import ExitStack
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
_requests = OrderedDict()
_REQUEST_LIMIT = 2048
_cpu = Counter()
_trace_pattern = re.compile(b"[0-9a-f]{32}")
_acquire = AsyncPoolRequest.wait_for_connection
_send = httpx.AsyncClient.send
_RPC = {
    "/internal/resolve": "resolve",
    "/internal/resolve-inbox": "resolve_inbox",
    "/internal/security-preview": "system",
    "/internal/inbox/snapshot": "list",
    "/internal/inbox/snapshot-v2": "list",
}
# The route probe and Inbox's own aggregate hooks measure some of the same
# intervals. Keep one source per name, and never copy arbitrary metric keys.
_ROUTE_STAGES = frozenset(
    "dependencies handler render resolve acquire sql commit validate lookup touch "
    "access find views flush pool_wait connect ping preview".split()
)
_INBOX_STAGES = frozenset("security cache_read cache_write chat decode assemble sort".split())
_RPC_STAGES = {
    f"{rpc}_{part}"
    for rpc in _RPC.values()
    for part in ("encode", "pool_wait", "before_io", "connect", "headers", "body", "total")
}
_COUNTS = {"rows", "preview_hits", "count_hits"} | {
    f"{rpc}_{direction}_bytes" for rpc in _RPC.values() for direction in ("request", "response")
}


def detail(name, value):
    ctx = _current.get()
    if not ctx or "timings" not in ctx:
        return
    timings = ctx["timings"]
    if name in _COUNTS:
        timings[name] += int(value)
    elif name in _INBOX_STAGES or name in _RPC_STAGES:
        timings[name] += round(value * 1_000_000)
    elif name.startswith(ctx["route"] + ".") and (stage := name.partition(".")[2]) in _ROUTE_STAGES:
        prefix = "preview_" if ctx.get("preview") and stage != "preview" else ""
        timings[prefix + stage] += round(value * 1_000_000)


def finish_request(ctx):
    # A retried RPC reuses the trace. Sum its contributions instead of
    # attributing only the final (usually successful) attempt to the request.
    timings = ctx["timings"]
    if "total" not in timings:
        timings["total"] = round((monotonic() - ctx["start"]) * 1_000_000)
    if ctx["route"] == "preview":
        # Split mode shares the request ID across both HTTP calls to Identity.
        # Keep the second RPC separate from the session validation.
        timings["preview_total"] = timings.pop("total")
        if "http" in timings:
            timings["preview_http"] = timings.pop("http")
        timings["preview_attempts"] += 1
    elif ctx["route"] == "session":
        timings["attempts"] += 1
    trace = ctx["id"]
    if trace in _requests:
        timings.update(_requests.pop(trace))
    _requests[trace] = timings
    if len(_requests) > _REQUEST_LIMIT:
        _requests.popitem(last=False)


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
    rpc = _RPC.get(request.url.path, "other")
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
    if rpc != "other" and "timings" in ctx:
        response.extensions["probe_rpc"] = rpc
    return response


def route_name(method, path):
    if path in ("/internal/resolve", "/internal/resolve-inbox"):
        return "session"
    if path == "/internal/security-preview":
        return "preview"
    if path in ("/internal/inbox/snapshot", "/internal/inbox/snapshot-v2"):
        return "snapshot"
    if path == "/v1/chats":
        return "list"
    if method == "GET" and path.startswith("/v1/profiles/by-username/"):
        return "search"
    if path.startswith("/v1/chats/"):
        return {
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
        ids = [v for k, v in scope["headers"] if k == b"x-load-trace"]
        trace = ids[0].decode() if len(ids) == 1 and _trace_pattern.fullmatch(ids[0]) else None
        start = monotonic()
        ctx = {"route": route, "id": trace, "stage": "entry", "last": "entry", "start": start}
        if trace and route != "other":
            ctx["timings"] = Counter()
            if route == "preview":
                ctx["preview"] = True
            if scope["path"] == "/internal/resolve-inbox":
                ctx["timings"]["resolve_inbox"] = 1
        token = _current.set(ctx)

        async def respond(message):
            if message["type"] == "http.response.start":
                now = monotonic()
                status = message["status"]
                if "timings" in ctx:
                    ctx["timings"]["http"] = round((now - start) * 1_000_000)
                if trace:
                    # The same public request can make multiple internal calls.
                    step = f"{status} {ctx['last']}"
                    _traces[trace] = f"{_traces[trace]} + {step}" if trace in _traces else step
                if route != "other":
                    record(f"{route}.http.{status}", now - start)
                    if "render" in ctx:
                        record(f"{route}.render", now - ctx["render"])
            await send(message)
            if (
                "timings" in ctx
                and message["type"] == "http.response.body"
                and not message.get("more_body")
            ):
                ctx["timings"]["total"] = round((monotonic() - start) * 1_000_000)

        try:
            return await app(scope, receive, respond)
        finally:
            _current.reset(token)
            if "timings" in ctx:
                finish_request(ctx)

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
                "_requests": _requests,
                "_cpu": _cpu.copy(),
            }
            await asyncio.to_thread(metrics._write, json.dumps(data, separators=(",", ":")))
            flushed = now


def instrument(stack):
    from aiokafka import AIOKafkaProducer
    from simplechat.bootstrap import inbox_metrics as metrics
    from simplechat.bootstrap import transport
    from simplechat.bootstrap.directory import RemoteSessions
    from simplechat.bootstrap.inbox import InboxService
    from simplechat.conversations.application.use_cases import ConversationService
    from simplechat.conversations.infrastructure.persistence.repository import (
        SqlConversationRepository,
    )
    from simplechat.identity.application.use_cases.security import SecurityService
    from simplechat.identity.application.use_cases.sessions import SessionService
    from simplechat.identity.infrastructure.persistence.sessions import SqlSessionStore
    from simplechat.messaging.application.use_cases import MessagingService
    from simplechat.messaging.infrastructure.persistence.repository import SqlMessageStore
    from sqlalchemy.engine.default import DefaultDialect
    from sqlalchemy.ext.asyncio import AsyncSession, AsyncSessionTransaction
    from sqlalchemy.pool import Pool
    from sqlalchemy.util.queue import AsyncAdaptedQueue

    aggregate = metrics.record

    def record(name, value):
        aggregate(name, value)
        detail(name, value)

    def replace(obj, name, fn):
        stack.enter_context(patch.object(obj, name, fn))

    replace(metrics, "record", record)
    decode = httpx.Response.json

    @wraps(decode)
    def response_json(response, *args, **kwargs):
        ctx = _current.get()
        rpc = response.extensions.get("probe_rpc")
        if not ctx or "timings" not in ctx or rpc not in _RPC.values():
            return decode(response, *args, **kwargs)
        start = monotonic()
        try:
            return decode(response, *args, **kwargs)
        finally:
            ctx["timings"][rpc + "_json"] += round((monotonic() - start) * 1_000_000)

    replace(httpx.Response, "json", response_json)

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
            if stage == "preview":
                ctx["preview"] = True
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
                if stage in ("handler", "validate", "preview"):
                    ctx["render"] = end
                if stage == "enqueue":
                    ctx["enqueued"] = end

        replace(obj, name, measured)

    for obj, name, stage in (
        (RemoteSessions, "resolve", "resolve"),
        (InboxService, "chat_list", "handler"),
        (ConversationService, "snapshot", "handler"),
        (ConversationService, "snapshot_v2", "handler"),
        (MessagingService, "history", "handler"),
        (MessagingService, "context", "handler"),
        (MessagingService, "events", "handler"),
        (MessagingService, "origins", "handler"),
        (SqlConversationRepository, "access", "access"),
        (SqlMessageStore, "find", "find"),
        (MessagingService, "_views", "views"),
        (AsyncSession, "flush", "flush"),
        (AsyncSessionTransaction, "__aexit__", "commit"),
        (SessionService, "resolve", "validate"),
        (SecurityService, "preview", "preview"),
        (SqlSessionStore, "access", "lookup"),
        (SqlSessionStore, "touch", "touch"),
        (AIOKafkaProducer, "send", "enqueue"),
    ):
        measure(obj, name, stage)
    before, after = metrics._before_sql, metrics._after_sql

    def measure_pool(obj, name, stage):
        original = getattr(obj, name)

        @wraps(original)
        def timed(*args, **kwargs):
            start = monotonic()
            try:
                return original(*args, **kwargs)
            finally:
                ctx = _current.get()
                if ctx and ctx["route"] not in ("other", "publish"):
                    record(f"{ctx['route']}.{stage}", monotonic() - start)

        replace(obj, name, timed)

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
    measure_pool(Pool, "connect", "acquire")
    measure_pool(AsyncAdaptedQueue, "get", "pool_wait")
    measure_pool(Pool, "_create_connection", "connect")
    measure_pool(DefaultDialect, "_do_ping_w_event", "ping")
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

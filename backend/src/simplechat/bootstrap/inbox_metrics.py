"""Opt-in aggregate diagnostics for the disposable Inbox workload.

No request bodies, account identifiers, URLs, query text or external exporters.
A file in the measured container is read through Compose, never through an API.
"""

import asyncio
import json
import os
from collections.abc import AsyncIterator, Iterator
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from tempfile import NamedTemporaryFile
from time import monotonic
from typing import Any

import httpx
from fastapi.encoders import jsonable_encoder
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.types import ASGIApp, Message, Receive, Scope, Send

enabled = os.environ.get("SIMPLECHAT_INBOX_DIAGNOSTICS") == "1"
_values: dict[str, list[float]] = {}
_request: ContextVar[dict[str, float] | None] = ContextVar("inbox_request", default=None)


def record(name: str, value: float) -> None:
    if enabled:
        row = _values.setdefault(name, [0, 0, 0])
        row[0] += 1
        row[1] += value
        row[2] = max(row[2], value)


@contextmanager
def _timed(name: str) -> Iterator[None]:
    start = monotonic()
    ctx = _request.get()
    if ctx is not None and name in ("snapshot", "cache_read", "cache_write"):
        ctx["db"] = start
    try:
        yield
    finally:
        end = monotonic()
        record(name, end - start)
        if ctx is not None and name in ("snapshot", "sort"):
            ctx["render"] = end


def stage(name: str) -> AbstractContextManager[None]:
    return _timed(name) if enabled else nullcontext()


class ListTiming:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] not in (
            "/v1/chats",
            "/internal/inbox/snapshot",
            "/internal/inbox/snapshot-v2",
        ):
            await self.app(scope, receive, send)
            return
        ctx: dict[str, float] = {}
        token = _request.set(ctx)
        start = monotonic()

        async def respond(message: Message) -> None:
            if message["type"] == "http.response.start":
                now = monotonic()
                record("handler", now - start)
                if "render" in ctx:
                    record("render", now - ctx["render"])
            await send(message)

        try:
            await self.app(scope, receive, respond)
        finally:
            _request.reset(token)


async def request(
    client: httpx.AsyncClient,
    url: str,
    path: str,
    body: dict[str, Any],
    headers: dict[str, str],
    attempt: int,
) -> httpx.Response:
    prefix = {
        "/internal/resolve": "resolve",
        "/internal/resolve-inbox": "resolve_inbox",
        "/internal/security-preview": "system",
        "/internal/inbox/snapshot": "list",
        "/internal/inbox/snapshot-v2": "list",
    }.get(path)
    if prefix is None:
        return await client.post(url + path, json=jsonable_encoder(body), headers=headers)

    start = monotonic()
    first = True
    events: dict[str, float] = {}

    async def trace(event_name: str, info: dict[str, Any]) -> None:
        nonlocal first
        if event_name == "pool.wait":
            record(prefix + "_pool_wait", info["seconds"])
            return
        now = monotonic()
        if first:
            # Includes dispatch/scheduling. HTTPX has no pool-acquired trace event.
            record(prefix + "_before_io", now - queued)
            first = False
        name, _, state = event_name.rpartition(".")
        metric = {
            "connection.connect_tcp": "connect",
            "http11.receive_response_headers": "headers",
            "http11.receive_response_body": "body",
        }.get(name)
        if metric is not None:
            if state == "started":
                events[metric] = now
            elif metric in events:
                record(prefix + "_" + metric, now - events.pop(metric))

    req = client.build_request(
        "POST",
        url + path,
        json=jsonable_encoder(body),
        headers=headers,
        extensions={"trace": trace},
    )
    queued = monotonic()
    record(prefix + "_encode", queued - start)
    record(prefix + "_request_bytes", len(req.content))
    if attempt:
        record(prefix + "_retry", 1)
    try:
        response = await client.send(req)
    except httpx.PoolTimeout:
        record(prefix + "_pool_timeout", 1)
        raise
    except asyncio.CancelledError:
        # The outer RPC deadline can fire before the client's own pool timeout.
        record(prefix + "_cancelled", 1)
        raise
    finally:
        record(prefix + "_total", monotonic() - start)
        if first:
            record(prefix + "_no_io", 1)
    record(prefix + "_response_bytes", len(response.content))
    if response.status_code >= 500:
        record(prefix + "_5xx", 1)
    return response


def _checkout(*_: Any) -> None:
    ctx = _request.get()
    if ctx and "db" in ctx:
        # Includes connection setup and the pre-ping, not just queue time.
        record("db_acquire", monotonic() - ctx.pop("db"))


def _before_sql(*_: Any) -> None:
    ctx = _request.get()
    if ctx is not None:
        ctx["sql"] = monotonic()


def _after_sql(*_: Any) -> None:
    ctx = _request.get()
    if ctx and "sql" in ctx:
        record("sql", monotonic() - ctx.pop("sql"))


def _write(data: str) -> None:
    with NamedTemporaryFile(dir="/tmp", mode="w", delete=False) as file:
        file.write(data)
    os.replace(file.name, "/tmp/inbox-metrics.json")


async def _sample() -> None:
    flushed = monotonic()
    while True:
        start = monotonic()
        await asyncio.sleep(0.1)
        now = monotonic()
        record("loop_lag", max(0, now - start - 0.1))
        if now - flushed >= 1:
            await asyncio.to_thread(_write, json.dumps(_values))
            flushed = now


@asynccontextmanager
async def running(engine: AsyncEngine) -> AsyncIterator[None]:
    hooks = (
        ("checkout", _checkout),
        ("before_cursor_execute", _before_sql),
        ("after_cursor_execute", _after_sql),
    )
    _values.clear()
    await asyncio.to_thread(_write, "{}")
    for name, handler in hooks:
        event.listen(engine.sync_engine, name, handler)
    try:
        async with asyncio.TaskGroup() as group:
            task = group.create_task(_sample())
            try:
                yield
            finally:
                task.cancel()
    finally:
        for name, handler in hooks:
            event.remove(engine.sync_engine, name, handler)

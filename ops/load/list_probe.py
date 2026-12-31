"""Failure-only Inbox probe mounted on disposable topology controls."""

import asyncio
from contextvars import ContextVar
from time import monotonic_ns
from unittest.mock import patch

import httpx
from httpcore._async.connection_pool import AsyncPoolRequest

HEADER = "X-Load-List-Failure"
ROUTES = {
    "/internal/resolve": "resolve",
    "/internal/resolve-inbox": "resolve_inbox",
    "/internal/security-preview": "preview",
    "/internal/inbox/snapshot": "snapshot",
    "/internal/inbox/snapshot-v2": "snapshot",
}
STAGES = {"pool", "dispatch", "connect", "send", "headers", "body", "complete"}
OUTCOMES = {"pending", "cancelled", "timeout", "transport", "response"}
_current = ContextVar("list_attempts", default=None)
_attempt = ContextVar("list_attempt", default=None)
_acquire = AsyncPoolRequest.wait_for_connection
_send = httpx.AsyncClient.send


def elapsed(start):
    return (monotonic_ns() - start) // 1000


async def acquire(self, timeout=None):  # noqa: ASYNC109 - match httpcore
    row = _attempt.get()
    if row is None or self.connection is not None:
        return await _acquire(self, timeout)
    row["stage"] = "pool"
    begin = monotonic_ns()
    try:
        conn = await _acquire(self, timeout)
        row["stage"] = "dispatch"
        return conn
    finally:
        row["pool_us"] += elapsed(begin)


async def send(self, request, **kwargs):
    rows = _current.get()
    operation = ROUTES.get(request.url.path)
    if rows is None or not operation:
        return await _send(self, request, **kwargs)
    row = dict(op=operation, stage="dispatch", outcome="pending", status=0, pool_us=0)
    rows.append(row)
    begin = monotonic_ns()
    prior = request.extensions.get("trace")

    async def trace(event, info):
        for keyword, name in (
            ("connect", "connect"),
            ("send_", "send"),
            ("response_headers", "headers"),
            ("response_body", "body"),
        ):
            if keyword in event:
                row["stage"] = name
                break
        if prior:
            await prior(event, info)

    request.extensions["trace"] = trace
    token = _attempt.set(row)
    try:
        response = await _send(self, request, **kwargs)
        row.update(stage="complete", outcome="response", status=response.status_code)
        return response
    except asyncio.CancelledError:
        row["outcome"] = "cancelled"
        raise
    except httpx.TimeoutException:
        row["outcome"] = "timeout"
        raise
    except httpx.TransportError:
        row["outcome"] = "transport"
        raise
    finally:
        row["total_us"] = elapsed(begin)
        _attempt.reset(token)


def failure_header(rows):
    # No URL, body, request identifiers or arbitrary exception text.
    return (
        ",".join(
            "{op}/{stage}/{outcome}/{status}/{pool_us}/{total_us}".format(**r)
            for r in rows[-6:]
            if "total_us" in r
        )
        or "inbox"
    )


def decode(header):
    if not header:
        return {"source": "unknown"}
    if header == "inbox":
        return {"source": "inbox", "attempts": []}
    rows = []
    for value in header.split(",")[:6]:
        fields = value.split("/")
        if (
            len(fields) != 6
            or fields[0] not in ROUTES.values()
            or fields[1] not in STAGES
            or fields[2] not in OUTCOMES
            or any(not f.isdecimal() or len(f) > 10 for f in fields[3:])
        ):
            return {"source": "unknown"}
        rows.append(
            dict(
                op=fields[0],
                stage=fields[1],
                outcome=fields[2],
                status=int(fields[3]),
                pool_us=int(fields[4]),
                total_us=int(fields[5]),
            )
        )
    return {"source": "inbox", "attempts": rows}


def measured(app):
    async def wrapper(scope, receive, send):
        if scope["type"] != "http" or scope["path"] != "/v1/chats":
            return await app(scope, receive, send)
        rows = []
        token = _current.set(rows)

        async def respond(message):
            if message["type"] == "http.response.start" and message["status"] >= 500:
                message = {
                    **message,
                    "headers": [
                        *message.get("headers", []),
                        (HEADER.lower().encode(), failure_header(rows).encode()),
                    ],
                }
            await send(message)

        try:
            return await app(scope, receive, respond)
        finally:
            _current.reset(token)

    return wrapper


if __name__ == "__main__":
    import uvicorn
    from simplechat.main import create_service

    with (
        patch.object(AsyncPoolRequest, "wait_for_connection", acquire),
        patch.object(httpx.AsyncClient, "send", send),
    ):
        uvicorn.run(measured(create_service()), host="0.0.0.0", port=8000, access_log=False)

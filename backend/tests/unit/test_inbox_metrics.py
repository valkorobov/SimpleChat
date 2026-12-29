"""Diagnostics on the disposable stack must remain aggregate and preserve RPC behavior."""

import asyncio
import json

import httpx
import pytest

from simplechat.bootstrap import inbox_metrics, transport
from simplechat.shared.errors import AppError


@pytest.fixture
def metrics(monkeypatch):
    values = {}
    monkeypatch.setattr(inbox_metrics, "enabled", True)
    monkeypatch.setattr(inbox_metrics, "_values", values)
    monkeypatch.setenv("SIMPLECHAT_INBOX_RPC_KEY", "s" * 64)
    return values


async def test_snapshot_trace_counts_retry_without_recording_payloads(metrics, monkeypatch):
    attempts = 0

    async def send(request):
        nonlocal attempts
        attempts += 1
        assert request.headers["x-internal-token"] == "s" * 64
        assert json.loads(request.content) == {"secret": "payload"}
        trace = request.extensions["trace"]
        await trace("pool.wait", {"seconds": 0.125})
        for event in (
            "connection.connect_tcp",
            "http11.receive_response_headers",
            "http11.receive_response_body",
        ):
            await trace(event + ".started", {"request": request})
            await trace(event + ".complete", {"data": b"private"})
        return httpx.Response(503 if attempts == 1 else 200, json={"data": "private"})

    monkeypatch.setattr(transport.dead_letters, "jitter", lambda _: 0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        monkeypatch.setattr(transport, "_http", client)
        assert await transport.post(
            "chat", "/internal/inbox/snapshot-v2", {"secret": "payload"}
        ) == {"data": "private"}
    assert metrics["list_retry"][0] == metrics["list_5xx"][0] == 1
    assert metrics["list_pool_wait"] == [2, 0.25, 0.125]
    for suffix in ("connect", "before_io", "headers", "body", "request_bytes", "response_bytes"):
        assert metrics["list_" + suffix][0] == 2
    assert all(value not in json.dumps(metrics) for value in ("s" * 64, "payload", "private"))


@pytest.mark.parametrize("error", [httpx.PoolTimeout, asyncio.CancelledError])
async def test_cancellation_before_io_is_not_necessarily_a_pool_timeout(
    metrics, monkeypatch, error
):
    async def fail(request):
        raise error("not recorded")

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as client:
        monkeypatch.setattr(transport, "_http", client)
        with pytest.raises(AppError if error is httpx.PoolTimeout else asyncio.CancelledError):
            await transport.post("identity", "/internal/resolve", {"activity": True})
    assert metrics["resolve_no_io"][0] == 1
    assert ("resolve_pool_timeout" in metrics) == (error is httpx.PoolTimeout)
    assert "resolve_retry" not in metrics
    assert "not recorded" not in json.dumps(metrics)


async def test_list_timing_ignores_other_requests_and_restores_context(metrics):
    async def handler(scope, receive, send):
        if scope["path"] == "/v1/chats":
            with inbox_metrics.stage("cache_read"):
                inbox_metrics._checkout()
                inbox_metrics._before_sql()
                inbox_metrics._after_sql()
            with inbox_metrics.stage("sort"):
                pass
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"[]"})

    app = inbox_metrics.ListTiming(handler)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        for path in ("/v1/chats", "/health"):
            assert (await c.get(path)).json() == []
            assert inbox_metrics._request.get() is None
    assert set(metrics) == {"handler", "render", "cache_read", "db_acquire", "sql", "sort"}
    assert all(row[0] == 1 for row in metrics.values())

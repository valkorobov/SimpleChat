"""Call discovery must never block chat or extend stale capabilities."""

import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from redis.exceptions import ConnectionError

from simplechat.bootstrap import call_health
from simplechat.bootstrap.call_health import Availability, CallHealth
from simplechat.bootstrap.call_runtime import CallRuntime
from simplechat.calls.infrastructure.config import CallPilot
from simplechat.shared.errors import AppError


async def test_cached_capabilities_expire_and_recover(monkeypatch: pytest.MonkeyPatch) -> None:
    uid, audio, stranger = uuid4(), uuid4(), uuid4()
    monitor = Availability(
        CallPilot(
            enabled=True,
            accounts=frozenset({uid, audio}),
            video=True,
            video_accounts=frozenset({uid}),
        )
    )
    now = 100.0
    monkeypatch.setattr(call_health, "monotonic", lambda: now)
    response = httpx.Response(200, json={"service": "calls", "audio": True, "video": True})

    def probe(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/health"
        assert "x-internal-token" not in request.headers
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        assert not monitor.supports(uid)
        await monitor.refresh(client)
        assert monitor.supports_video(uid)
        assert monitor.supports(audio) and not monitor.supports_video(audio)
        assert not monitor.supports(stranger)
        now += 10
        response = httpx.Response(503)
        await monitor.refresh(client)
        assert monitor.supports(uid)
        now += 5
        assert not monitor.supports(uid) and not monitor.supports_video(uid)
        response = httpx.Response(200, json={"service": "calls", "audio": "false", "video": True})
        await monitor.refresh(client)
        assert not monitor.supports(uid)
        response = httpx.Response(200, json={"service": "calls", "audio": True, "video": False})
        await monitor.refresh(client)
        assert monitor.supports(uid) and not monitor.supports_video(uid)
        response = httpx.Response(200, json={"service": "calls", "audio": False, "video": False})
        await monitor.refresh(client)
        assert not monitor.supports(uid)


@pytest.mark.parametrize("enabled", [True, False])
async def test_monitor_runs_only_for_pilot_and_is_cancelled(
    enabled: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monitor = Availability(CallPilot(enabled=enabled))
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def blocked(client: httpx.AsyncClient) -> None:
        assert "x-internal-token" not in client.headers
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(monitor, "refresh", blocked)
    async with asyncio.timeout(2), monitor.running():
        await asyncio.sleep(0)
        assert started.is_set() == enabled
        assert not monitor.supports(uuid4())
    assert cancelled.is_set() == enabled


async def test_calls_health_tracks_redis_even_with_pilot_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SIMPLECHAT_CALLS", "0")
    runtime = CallRuntime("redis://localhost")
    assert runtime.commands.connection_pool is not runtime.subscriptions.connection_pool
    ping = AsyncMock(return_value=True)
    monkeypatch.setattr(runtime.commands, "ping", ping)
    async with runtime.running():
        assert await runtime.health() == CallHealth(service="calls", audio=False, video=False)
        ping.side_effect = ConnectionError()
        with pytest.raises(AppError) as error:
            await runtime.health()
        assert error.value.status == 503

"""Calls reports Redis availability independently of the pilot."""

from unittest.mock import AsyncMock

import pytest
from redis.exceptions import ConnectionError

from simplechat.bootstrap.call_health import CallHealth
from simplechat.bootstrap.call_runtime import CallRuntime
from simplechat.shared.errors import AppError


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

"""Resources owned by the Calls worker, independent of the Realtime subscriber."""

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

from simplechat.bootstrap.call_health import CallHealth
from simplechat.bootstrap.calls import Calls
from simplechat.bootstrap.group_calls import GroupCalls
from simplechat.calls.infrastructure.config import CallConfig
from simplechat.calls.infrastructure.groups import Rooms
from simplechat.calls.infrastructure.livekit import GroupPolicy, LiveKit
from simplechat.calls.infrastructure.redis import CallStore
from simplechat.shared import telemetry
from simplechat.shared.errors import AppError
from simplechat.sync.infrastructure.notifications import CHANNEL


def _pool(url: str, limit: int) -> Redis:
    # Never replay a consumed ticket or a Lua transition after losing a response.
    return Redis.from_url(
        url,
        max_connections=limit,
        socket_timeout=3,
        socket_connect_timeout=2,
        decode_responses=True,
        retry=Retry(NoBackoff(), 0),
    )


class CallRuntime:
    def __init__(self, redis_url: str) -> None:
        self.commands = _pool(redis_url, 64)
        # Each socket holds a subscription until disconnect. Keep commands available.
        self.subscriptions = _pool(redis_url, 512)
        self.store = CallStore(self.commands, CHANNEL, subscriptions=self.subscriptions)
        self.service = Calls(self.store, CallConfig.load())
        self.groups = GroupCalls(Rooms(self.commands, CHANNEL), LiveKit(GroupPolicy.load()))

    async def health(self) -> CallHealth:
        try:
            async with asyncio.timeout(0.8):
                await self.commands.ping()
        except (RedisError, OSError, TimeoutError) as error:
            telemetry.metrics.up.set(0)
            raise AppError("realtime_unavailable", 503) from error
        telemetry.metrics.up.set(1)
        config = self.service.config
        return CallHealth(service="calls", audio=config.enabled, video=config.video)

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        config = self.service.config
        if os.getenv("SIMPLECHAT_CALLS") == "1" and not config.enabled:
            telemetry.metrics.calls.add(1, {"event": "invalid_configuration"})
        elif config.enabled and os.getenv("SIMPLECHAT_VIDEO_CALLS") == "1" and not config.video:
            telemetry.metrics.calls.add(1, {"event": "invalid_video_configuration"})
        async with self.commands, self.subscriptions:
            worker = asyncio.create_task(self.groups.run()) if self.groups.config.enabled else None
            try:
                yield
            finally:
                if worker:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
                await self.groups.sfu.close()
                await self.service.close()

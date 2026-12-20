"""One Redis subscription per WebSocket process and one publish per Kafka delivery."""

import asyncio
import logging
from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import RedisError

from simplechat.sync.domain import Change, PresenceChange
from simplechat.sync.infrastructure.notifications import CHANNEL, encode
from simplechat.sync.infrastructure.runtime import SignalHub

logger = logging.getLogger(__name__)


class RedisRuntime(SignalHub):
    def __init__(self, redis: Redis, channel: str = CHANNEL) -> None:
        super().__init__()
        self.redis = redis
        self.channel = channel

    async def publish(self, change: Change) -> None:
        await self.redis.publish(self.channel, encode(change))

    async def presence_changed(self, account_ids: set[UUID]) -> None:
        # Send only the recipient of an invalidation. The subject, status and
        # timestamp are accessible exclusively through the authorized snapshot.
        if account_ids:
            async with self.redis.pipeline(transaction=False) as pipe:
                for uid in account_ids:
                    pipe.publish(self.channel, encode(PresenceChange(uid)))
                await pipe.execute()

    async def _listen(self) -> None:
        delay = 1
        while True:
            try:
                async with self.redis.pubsub() as bus:
                    await bus.subscribe(self.channel)
                    ack = await bus.get_message(timeout=5)
                    if not ack or ack["type"] != "subscribe":
                        raise RedisError("Subscription not acknowledged")
                    self._available = True
                    self._started.set()
                    delay = 1
                    while True:
                        frame = await bus.get_message(timeout=5)
                        if frame is None:
                            await bus.ping()
                            frame = await bus.get_message(timeout=3)
                        # A silent resubscribe may have missed messages too.
                        if not frame or frame["type"] not in ("message", "pong"):
                            raise RedisError("Subscription interrupted")
                        if frame["type"] == "message":
                            self._dispatch(frame["data"])
            except (RedisError, OSError, UnicodeError):
                logger.warning("Realtime signals unavailable, retrying in %s s", delay)
            finally:
                self._interrupt()
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

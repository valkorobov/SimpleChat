"""One Redis subscription per WebSocket process and one publish per Kafka delivery."""

import asyncio
import logging

from opentelemetry.trace import SpanKind
from redis.asyncio import Redis
from redis.exceptions import RedisError

from simplechat.shared import telemetry
from simplechat.sync.domain import Change
from simplechat.sync.infrastructure.notifications import CHANNEL, encode
from simplechat.sync.infrastructure.runtime import SignalHub

logger = logging.getLogger(__name__)


class RedisRuntime(SignalHub):
    def __init__(self, redis: Redis, channel: str = CHANNEL) -> None:
        super().__init__()
        self.redis = redis
        self.channel = channel

    async def publish(self, change: Change) -> None:
        with telemetry.span("redis.publish", SpanKind.PRODUCER):
            payload = encode(change)
            parent = telemetry.parent()
            await self.redis.publish(self.channel, f"{payload}|{parent}" if parent else payload)

    async def _listen(self) -> None:
        delay = 1
        telemetry.metrics.up.set(0)
        while True:
            try:
                async with self.redis.pubsub() as bus:
                    await bus.subscribe(self.channel)
                    ack = await bus.get_message(timeout=5)
                    if not ack or ack["type"] != "subscribe":
                        raise RedisError("Subscription not acknowledged")
                    self._available = True
                    telemetry.metrics.up.set(1)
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
                            payload, _, parent = frame["data"].partition("|")
                            with telemetry.span(
                                "redis.receive", SpanKind.CONSUMER, source=parent, linked=True
                            ):
                                self._dispatch(payload)
            except (RedisError, OSError, UnicodeError) as error:
                telemetry.failure("redis.listen", error)
                logger.warning("Realtime signals unavailable, retrying in %s s", delay)
            finally:
                self._interrupt()
                telemetry.metrics.up.set(0)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

"""Bounded record retries and authenticated quarantine. No original data in logs or metadata."""

import asyncio
import base64
import hashlib
import json
import os
import random
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from typing import Any, Literal

from aiokafka import AIOKafkaProducer
from aiokafka.errors import KafkaError
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import BaseModel, ConfigDict, Field
from redis.exceptions import RedisError
from sqlalchemy.exc import DataError, IntegrityError, SQLAlchemyError

from simplechat.shared import telemetry

TOPIC = "delivery.dlq.v1"
OWNERS = {
    "profile.directory.v1": ("profile", {"identity.events.v1"}),
    "chat.profiles.v1": ("chat", {"identity.events.v1"}),
    "chat-media": ("chat", {"media.events.v1"}),
    "realtime.v1": ("realtime", {"identity.events.v1", "chat.events.v1"}),
    "notifications.v1": ("notifications", {"identity.events.v1", "notification.commands.v1"}),
    "media": ("media", {"media.commands.v1"}),
}
BACKOFF = (0.25, 1.0)


class InvalidRecord(ValueError):
    """The record cannot be decoded or does not match the v1 envelope."""


def key_from_env() -> AESGCM:
    key = bytes.fromhex(os.environ.get("SIMPLECHAT_DLQ_KEY", ""))
    if len(key) != 32:
        raise ValueError("Missing or invalid service DLQ key. Run ./simplechat backend-up")
    return AESGCM(key)


class Envelope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    group: str
    topic: str
    partition: int = Field(ge=0)
    offset: int = Field(ge=0)
    failed_at: datetime
    attempts: int = Field(ge=1)
    reason: Literal["invalid_record", "handler_failed"]
    traceparent: str | None = None

    def identifier(self) -> bytes:
        # A crash after the DLQ ack but before the offset commit can repeat this key.
        position = [self.group, self.topic, self.partition, self.offset]
        return hashlib.sha256(json.dumps(position).encode()).hexdigest().encode()

    def authenticated_data(self) -> bytes:
        return json.dumps(
            self.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
        ).encode()


class Letter(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    source: Envelope
    sealed: str = Field(repr=False)

    @classmethod
    def seal(
        cls, cipher: AESGCM, source: Envelope, key: bytes | None, value: bytes | None
    ) -> "Letter":
        # A single base64 encoding also fits an original broker-sized record in the 2 MiB DLQ.
        nonce = os.urandom(12)
        raw = len(key or b"").to_bytes(4, "big") + (key or b"") + (value or b"")
        data = nonce + cipher.encrypt(nonce, raw, source.authenticated_data())
        return cls(source=source, sealed=base64.b64encode(data).decode())

    def open(self, cipher: AESGCM, group: str, identifier: bytes) -> tuple[bytes, bytes]:
        if (
            self.source.group != group
            or self.source.topic not in OWNERS[group][1]
            or self.source.identifier() != identifier
        ):
            raise InvalidRecord("Unexpected dead letter origin")
        data = base64.b64decode(self.sealed, validate=True)
        raw = cipher.decrypt(data[:12], data[12:], self.source.authenticated_data())
        boundary = 4 + int.from_bytes(raw[:4], "big")
        return raw[4:boundary], raw[boundary:]


class Quarantine:
    def __init__(self, group: str, brokers: str, stack: AsyncExitStack):
        self.group = group
        self.brokers = brokers
        self.cipher = key_from_env()
        self.stack = stack
        self.producer: AIOKafkaProducer | None = None

    async def publish(self, message: Any, attempts: int, error: Exception) -> None:
        source = Envelope(
            group=self.group,
            topic=message.topic,
            partition=message.partition,
            offset=message.offset,
            attempts=attempts,
            failed_at=datetime.now(UTC),
            traceparent=telemetry.parent(),
            reason="invalid_record" if isinstance(error, InvalidRecord) else "handler_failed",
        )
        letter = Letter.seal(self.cipher, source, message.key, message.value)
        if self.producer is None:
            self.producer = AIOKafkaProducer(
                bootstrap_servers=self.brokers,
                enable_idempotence=True,
                request_timeout_ms=5000,
                max_request_size=2 * 1024 * 1024,
            )
            self.stack.push_async_callback(self.producer.stop)
            await self.producer.start()
        async with asyncio.timeout(10):
            await self.producer.send_and_wait(
                TOPIC, letter.model_dump_json().encode(), key=source.identifier()
            )
        labels = {"group": self.group, "topic": source.topic, "reason": source.reason}
        telemetry.metrics.dead_letters.add(1, labels)
        telemetry.log(
            "kafka.quarantined",
            {
                **labels,
                "partition": source.partition,
                "offset": source.offset,
                "attempts": attempts,
            },
            failed=True,
        )


def unavailable(error: Exception) -> bool:
    # Dependency outages can affect every message. Leave offsets untouched and rejoin.
    if isinstance(error, (DataError, IntegrityError)):
        return False
    return isinstance(error, (OSError, TimeoutError, RedisError, KafkaError, SQLAlchemyError))


def jitter(seconds: float) -> float:
    return random.uniform(seconds / 2, seconds)


async def dispatch(message: Any, handle: Callable[[], Awaitable[None]], dlq: Quarantine) -> None:
    for attempt in range(1, len(BACKOFF) + 2):
        try:
            async with asyncio.timeout(10):
                await handle()
            return
        except Exception as error:
            if unavailable(error):
                raise
            if isinstance(error, InvalidRecord) or attempt > len(BACKOFF):
                await dlq.publish(message, attempt, error)
                return
            telemetry.metrics.retries.add(1, {"group": dlq.group, "topic": message.topic})
            await asyncio.sleep(jitter(BACKOFF[attempt - 1]))

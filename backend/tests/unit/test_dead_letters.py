import asyncio
import json
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from aiokafka import TopicPartition
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from redis.exceptions import RedisError
from sqlalchemy.exc import OperationalError

from simplechat.bootstrap import dead_letters as dlq
from simplechat.bootstrap import transport
from simplechat.shared.errors import AppError

GROUP = "chat.profiles.v1"
TOPIC = "identity.events.v1"


def record():
    key = str(uuid4())
    value = json.dumps(
        {
            "topic": TOPIC,
            "event_id": str(uuid4()),
            "key": key,
            "kind": "profile.changed",
            "created_at": datetime.now(UTC).isoformat(),
            "payload": {"username": "hidden-value", "display_name": "private"},
        }
    ).encode()
    return SimpleNamespace(
        topic=TOPIC, key=key.encode(), value=value, partition=2, offset=3, headers=[]
    )


@pytest.fixture(autouse=True)
def config(monkeypatch):
    monkeypatch.setenv("SIMPLECHAT_DLQ_KEY", "CA" * 32)
    monkeypatch.setenv("SIMPLECHAT_KAFKA_BOOTSTRAP_SERVERS", "test")
    monkeypatch.setattr(dlq, "jitter", lambda _: 0)


async def test_quarantine_keeps_original_private_and_checks_origin():
    message = record()
    quarantine = dlq.Quarantine(GROUP, "test", AsyncExitStack())
    quarantine.producer = AsyncMock()
    handler = AsyncMock(side_effect=RuntimeError("secret details"))
    await transport._deliver(message, GROUP, handler, quarantine)
    assert handler.await_count == 3
    sent = quarantine.producer.send_and_wait
    sent.assert_awaited_once()
    topic, raw = sent.await_args.args
    assert topic == dlq.TOPIC and b"hidden-value" not in raw and b"secret" not in raw
    letter = dlq.Letter.model_validate_json(raw)
    assert letter.source.reason == "handler_failed" and letter.source.attempts == 3
    identifier = sent.await_args.kwargs["key"]
    assert letter.open(quarantine.cipher, GROUP, identifier) == (message.key, message.value)
    with pytest.raises(dlq.InvalidRecord):
        letter.open(quarantine.cipher, "notifications.v1", identifier)
    with pytest.raises(InvalidTag):
        letter.open(AESGCM(bytes(32)), GROUP, identifier)
    tampered = letter.model_copy(
        update={"source": letter.source.model_copy(update={"attempts": 2})}
    )
    with pytest.raises(InvalidTag):
        tampered.open(quarantine.cipher, GROUP, identifier)


@pytest.mark.parametrize("reason", ["json", "topic", "key", "kind", "date", "tombstone"])
async def test_bad_envelope_does_not_run_handler(reason):
    message = record()
    if reason == "topic":
        message.topic = "media.commands.v1"
    if reason == "key":
        message.key = b"wrong"
    if reason == "json":
        message.value = b"malformed"
    if reason == "tombstone":
        message.value = None
    if reason in ("date", "kind"):
        data = json.loads(message.value)
        data["created_at" if reason == "date" else "kind"] = (
            "2024-01-01" if reason == "date" else "unsupported"
        )
        message.value = json.dumps(data).encode()
    handler = AsyncMock()
    quarantine = SimpleNamespace(publish=AsyncMock(), group=GROUP)
    await transport._deliver(message, GROUP, handler, quarantine)
    handler.assert_not_awaited()
    quarantine.publish.assert_awaited_once()
    assert quarantine.publish.await_args.args[1] == 1


@pytest.mark.parametrize(
    "exc",
    [
        RedisError(),
        OperationalError(None, None, OSError()),
        OSError(),
        TimeoutError(),
        asyncio.CancelledError(),
    ],
)
async def test_outage_and_cancellation_are_never_quarantined(exc):
    quarantine = SimpleNamespace(publish=AsyncMock(), group=GROUP)
    handler = AsyncMock(side_effect=exc)
    with pytest.raises(type(exc)):
        await transport._deliver(record(), GROUP, handler, quarantine)
    quarantine.publish.assert_not_awaited()
    handler.assert_awaited_once()


async def test_retry_success_is_not_sent_to_dlq():
    quarantine = SimpleNamespace(publish=AsyncMock(), group=GROUP)
    handler = AsyncMock(side_effect=[RuntimeError(), None])
    await transport._deliver(record(), GROUP, handler, quarantine)
    assert handler.await_count == 2
    quarantine.publish.assert_not_awaited()


@pytest.mark.parametrize("failed", [True, False])
async def test_commit_follows_dlq_ack_and_next_valid_record(monkeypatch, failed):
    bad, good = record(), record()
    bad.value = b"{"
    good.offset = 4
    partition = TopicPartition(TOPIC, 2)
    consumer = MagicMock()
    consumer.start = consumer.stop = AsyncMock()
    consumer.getmany = AsyncMock(side_effect=[{partition: [bad, good]}, asyncio.CancelledError()])
    consumer.commit = AsyncMock()
    monkeypatch.setattr(transport, "AIOKafkaConsumer", lambda *a, **kw: consumer)
    publish = AsyncMock(side_effect=OSError() if failed else None)
    monkeypatch.setattr(dlq.Quarantine, "publish", publish)
    handler = AsyncMock()
    if failed:
        # Interrupt reconnect to inspect the failed iteration.
        monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        await transport.consume(GROUP, [TOPIC], handler, batch=AsyncMock(return_value=True))
    publish.assert_awaited_once()
    if failed:
        handler.assert_not_awaited()
        consumer.commit.assert_not_awaited()
    else:
        handler.assert_awaited_once()
        consumer.commit.assert_awaited_once_with({partition: 5})


@pytest.mark.parametrize("outcome", ["accepted", "mixed", "invalid", "outage", "traced"])
async def test_batch_commit_and_fallback(monkeypatch, outcome):
    a, b = record(), record()
    b.offset = 4
    if outcome == "traced":
        b.headers = [("traceparent", f"00-{'ab' * 16}-{'cd' * 8}-01".encode())]
    partition = TopicPartition(TOPIC, 2)
    consumer = MagicMock()
    consumer.start = consumer.stop = AsyncMock()
    consumer.getmany = AsyncMock(side_effect=[{partition: [a, b]}, asyncio.CancelledError()])
    consumer.commit = AsyncMock()
    monkeypatch.setattr(transport, "AIOKafkaConsumer", lambda *a, **kw: consumer)
    handler = AsyncMock()

    async def batch(events):
        assert [str(event.key).encode() for event in events] == [a.key, b.key]
        consumer.commit.assert_not_awaited()
        if outcome == "outage":
            raise OSError()
        if outcome == "invalid":
            raise ValueError()
        return outcome in {"accepted", "traced"}

    if outcome == "outage":
        monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        await transport.consume(GROUP, [TOPIC], handler, batch=batch)
    assert handler.await_count == (2 if outcome in {"mixed", "invalid", "traced"} else 0)
    if outcome == "outage":
        consumer.commit.assert_not_awaited()
    else:
        consumer.commit.assert_awaited_once_with({partition: 5})


async def test_batch_budget_exhaustion_falls_back_but_dependency_timeout_propagates(monkeypatch):
    records = [record(), record()]
    with pytest.raises(TimeoutError):
        await transport._try_batch(records, GROUP, AsyncMock(side_effect=TimeoutError()))

    timeout = asyncio.timeout
    monkeypatch.setattr(asyncio, "timeout", lambda _: timeout(0))

    async def slow(events):
        await asyncio.sleep(0)
        return True

    assert not await transport._try_batch(records, GROUP, slow)


@pytest.mark.parametrize(
    ("path", "responses", "expected_calls"),
    [
        ("/internal/realtime/active", [503, 200], 2),
        ("/internal/profiles", [502, 503], 2),
        ("/internal/realtime/active", [403], 1),
        ("/internal/realtime/consume", [503], 1),
        ("/internal/resolve", [503], 1),
    ],
)
async def test_http_retries_only_explicitly_idempotent_reads(
    monkeypatch, path, responses, expected_calls
):
    calls = []

    def answer(request):
        calls.append(request)
        return httpx.Response(responses[len(calls) - 1], json={"code": "test"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        monkeypatch.setattr(transport, "_http", client)
        if responses[-1] == 200:
            assert await transport.post("identity", path, {"activity": True}) == {"code": "test"}
        else:
            with pytest.raises(AppError) as exc:
                await transport.post("identity", path, {"activity": True})
            assert exc.value.status == responses[-1]
    assert len(calls) == expected_calls

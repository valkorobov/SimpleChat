"""Startup and polling costs shared across service replicas."""

import asyncio
import subprocess
import sys
from unittest.mock import AsyncMock, Mock

import pytest

from simplechat.bootstrap import transport


@pytest.mark.parametrize("wait", [None, "500", "1000", "2000"])
async def test_fetch_wait_does_not_change_other_consumer_settings(monkeypatch, wait):
    if wait is None:
        monkeypatch.delenv("SIMPLECHAT_KAFKA_FETCH_WAIT_MS", raising=False)
    else:
        monkeypatch.setenv("SIMPLECHAT_KAFKA_FETCH_WAIT_MS", wait)
    monkeypatch.setenv("SIMPLECHAT_KAFKA_BOOTSTRAP_SERVERS", "unused")
    monkeypatch.setenv("SIMPLECHAT_DLQ_KEY", "00" * 32)
    consumer = AsyncMock()
    consumer.getmany.side_effect = [{}, asyncio.CancelledError]
    factory = Mock(return_value=consumer)
    monkeypatch.setattr(transport, "AIOKafkaConsumer", factory)
    with pytest.raises(asyncio.CancelledError):
        await transport.consume("media", ["media.commands.v1"], AsyncMock())
    settings = factory.call_args.kwargs
    assert settings["fetch_max_wait_ms"] == int(wait or "500")
    assert settings["fetch_min_bytes"] == 1
    assert not settings["enable_auto_commit"]
    consumer.getmany.assert_awaited_with(timeout_ms=1000, max_records=100)
    consumer.commit.assert_not_awaited()
    consumer.stop.assert_awaited_once()


def test_invalid_fetch_wait_rejected(monkeypatch):
    monkeypatch.setenv("SIMPLECHAT_KAFKA_FETCH_WAIT_MS", "0")
    with pytest.raises(ValueError, match="SIMPLECHAT_KAFKA_FETCH_WAIT_MS"):
        transport._fetch_wait_ms()


def test_presence_openapi_does_not_load_media_or_otlp_exporters():
    # Other tests import all roles into one interpreter.
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from simplechat.main import Settings, create_app

app = create_app(Settings(
    service="presence", database_url="postgresql+asyncpg://localhost/test",
    redis_url="redis://localhost", refresh_key=b"",
))
assert app.openapi()["paths"]
assert not {"boto3", "PIL", "pillow_heif", "opentelemetry.exporter.otlp"} & sys.modules.keys()
""",
        ],
        check=True,
    )

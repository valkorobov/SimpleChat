"""Local commit hints accelerate the publisher without replacing reconciliation."""

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import async_sessionmaker

from simplechat.bootstrap import transport
from simplechat.identity.infrastructure.persistence.models import AccountRow, ProfileRow

pytestmark = pytest.mark.integration


async def test_only_local_committed_writes_wake_the_publisher(engine, identity_engine):
    chat = async_sessionmaker(engine)
    identity = async_sessionmaker(identity_engine)
    messages = transport._outbox_wakeup(chat)
    profiles = transport._outbox_wakeup(identity)
    async with chat() as session:
        async with session.begin():
            await transport.emit(session, "chat.events.v1", uuid4(), "user.changed", {})
            await session.rollback()
        async with session.begin():
            await session.execute(text("SELECT 1"))
            await session.execute(select(transport.Outbox))
        assert not messages.is_set()
        async with session.begin():
            await session.execute(
                insert(transport.Inbox).values(consumer="chat-media", event_id=uuid4())
            )
        assert not messages.is_set()
        async with session.begin():
            async with session.begin_nested():
                await transport.emit(session, "chat.events.v1", uuid4(), "user.changed", {})
            assert not messages.is_set()
    assert messages.is_set() and not profiles.is_set()
    messages.clear()

    # Acknowledging a batch and checking the empty queue cannot start a busy loop.
    producer = AsyncMock()
    producer.send.return_value = asyncio.get_running_loop().create_future()
    producer.send.return_value.set_result(None)
    assert await transport.publish_batch(chat, producer) == 1
    assert await transport.publish_batch(chat, producer) == 0
    assert not messages.is_set()

    # Profile writes generate outbox rows via PostgreSQL triggers.
    uid = uuid4()
    async with identity.begin() as session:
        session.add(AccountRow(id=uid, login="alice", created_at=datetime.now(UTC)))
        await session.flush()
        session.add(ProfileRow(account_id=uid, username="alice", display_name="Alice"))
        await session.flush()
        assert not profiles.is_set()
    assert profiles.is_set()
    profiles.clear()
    async with identity.begin() as session:
        await session.execute(update(ProfileRow).values(display_name="Ally"))
    assert profiles.is_set() and not messages.is_set()
    async with identity() as session:
        kinds = list(await session.scalars(select(transport.Outbox.kind)))
        assert kinds == ["profile.changed", "profile.changed"]


async def test_publisher_reconciles_commits_without_local_hints(engine, monkeypatch):
    producer = AsyncMock()
    producer.send.return_value = asyncio.get_running_loop().create_future()
    producer.send.return_value.set_result(None)
    monkeypatch.setattr(transport, "AIOKafkaProducer", lambda **kwargs: producer)
    monkeypatch.setenv("SIMPLECHAT_KAFKA_BOOTSTRAP_SERVERS", "unused")
    checked = asyncio.Event()
    published = asyncio.Event()
    batch = transport.publish_batch

    async def observe(database, broker):
        count = await batch(database, broker)
        if not count:
            (published if producer.send.await_count else checked).set()
        return count

    monkeypatch.setattr(transport, "publish_batch", observe)
    worker = asyncio.create_task(transport.publish(async_sessionmaker(engine)))
    try:
        async with asyncio.timeout(5):
            await checked.wait()
            async with async_sessionmaker(engine).begin() as other:
                await transport.emit(other, "chat.events.v1", uuid4(), "user.changed", {})
            await published.wait()
    finally:
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker
    producer.send.assert_awaited_once()
    producer.stop.assert_awaited_once()


async def test_chat_write_listener_requires_commit_and_resubscribes(engine, monkeypatch):
    ready = asyncio.Event()
    voice = asyncio.Event()
    listeners = []
    connect = transport.asyncpg.connect

    async def observe(*args, **kwargs):
        conn = await connect(*args, **kwargs)
        if kwargs.get("server_settings", {}).get("application_name") == "chat-write-listener":
            listeners.append(conn)
        return conn

    monkeypatch.setattr(transport.asyncpg, "connect", observe)
    monkeypatch.setattr(transport.dead_letters, "jitter", lambda _: 0)
    listener = asyncio.create_task(
        transport._listen_chat_write(engine.url.render_as_string(hide_password=False), ready, voice)
    )
    notify = text("SELECT pg_notify('chat_write_outbox','')")
    try:
        async with asyncio.timeout(5):
            for attempt in (1, 2):
                # The first wake on each connection reconciles missed commits.
                await ready.wait()
                assert len(listeners) == attempt
                assert voice.is_set()
                ready.clear()
                voice.clear()
                async with engine.begin() as writer:
                    await writer.execute(text("NOTIFY voice_transcription"))
                    assert not voice.is_set()
                await voice.wait()
                assert not ready.is_set()
                voice.clear()
                async with engine.begin() as writer:
                    await writer.execute(notify)
                    await writer.rollback()
                async with engine.begin() as writer:
                    await writer.execute(notify)
                    assert not ready.is_set()
                await ready.wait()
                ready.clear()
                if attempt == 1:
                    listeners[0].terminate()
    finally:
        listener.cancel()
        with pytest.raises(asyncio.CancelledError):
            await listener
    assert all(conn.is_closed() for conn in listeners)

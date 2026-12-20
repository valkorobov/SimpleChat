"""Use real PostgreSQL transactions, but pump Kafka envelopes in process."""

import asyncio
import threading
from collections.abc import AsyncIterator
from datetime import timedelta
from unittest.mock import MagicMock, call
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from simplechat.bootstrap.media import (
    COMMANDS,
    EVENTS,
    _publish,
    receive_command,
    receive_result,
    reconcile,
)
from simplechat.bootstrap.services import Services
from simplechat.bootstrap.settings import Settings
from simplechat.bootstrap.transport import Database, Event, Outbox, apply_once
from simplechat.media.infrastructure import processing
from simplechat.media.infrastructure.jobs import run_one
from simplechat.media.infrastructure.persistence.models import AssetRow, MediaJob
from simplechat.media.infrastructure.storage import Storage
from simplechat.shared.runtime import SystemClock
from tests.integration.test_media import picture

pytestmark = pytest.mark.integration


@pytest.fixture
async def registry(engine: AsyncEngine, settings: Settings) -> AsyncIterator[tuple[Database, UUID]]:
    async with AsyncSession(engine) as session:
        profile = await Services(session, settings).accounts.bootstrap_admin(
            "private_admin", "password-for-test", "admin", "Администратор"
        )
    chat = create_async_engine(
        settings.database_url, connect_args={"server_settings": {"simplechat.service": "chat"}}
    )
    try:
        db = async_sessionmaker(chat, expire_on_commit=False)
        now = SystemClock().now()
        identifier = uuid4()
        async with db.begin() as session:
            session.add(
                AssetRow(
                    id=identifier,
                    upload_id=uuid4(),
                    owner_id=profile.account_id,
                    kind="avatar",
                    name="private-name.JPG",
                    size=len(picture()),
                    mime="image/jpeg",
                    created_at=now,
                    available_at=now,
                    status="pending",
                )
            )
        yield db, identifier
    finally:
        await chat.dispose()


async def latest(db: Database, topic: str) -> Event:
    async with db.begin() as session:
        row = await session.scalar(
            select(Outbox).where(Outbox.topic == topic).order_by(Outbox.id.desc())
        )
        assert row
        return Event(row.event_id, topic, row.key, row.kind, row.payload, row.created_at)


async def process(db: Database, identifier: UUID) -> Event:
    async with db.begin() as session:
        row = await session.get(AssetRow, identifier)
        assert row
        row.status = "processing"
    cmd = await latest(db, COMMANDS)
    assert cmd.kind == "media.process"
    assert cmd.payload["suffix"] == ".jpg" and "private-name" not in str(cmd.payload)
    await apply_once(db, "media", receive_command, cmd)
    await apply_once(db, "media", receive_command, cmd)
    return cmd


async def test_ready_cleanup_and_replay(
    registry: tuple[Database, UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    db, identifier = registry
    storage = MagicMock(spec=Storage)
    storage.get.return_value = picture()
    monkeypatch.setattr(processing, "_scan", lambda _: None)
    async with db() as session:
        row = await session.get(AssetRow, identifier)
        assert row
        row.status = "processing"
        await session.flush()
        await session.rollback()
    async with db.begin() as session:
        assert await session.scalar(select(Outbox).where(Outbox.topic == COMMANDS)) is None

    cmd = await process(db, identifier)
    assert await run_one(db, storage, _publish, SystemClock().now())
    result = await latest(db, EVENTS)
    assert result.kind == "media.ready" and result.payload["width"] == 512
    await apply_once(db, "chat-media", receive_result, result)
    async with db.begin() as session:
        asset = await session.get(AssetRow, identifier)
        assert asset and asset.status == "ready" and asset.content_type == "image/jpeg"
        asset.status = "attached"
    assert not await reconcile(db, SystemClock().now())
    async with db.begin() as session:
        asset = await session.get(AssetRow, identifier)
        assert asset
        asset.created_at -= timedelta(minutes=12)
    assert await reconcile(db, SystemClock().now()) == 1
    cleanup = await latest(db, COMMANDS)
    assert cleanup.kind == "media.delete"
    assert cleanup.payload["incoming"] and not cleanup.payload["private"]
    await apply_once(db, "media", receive_command, cleanup)
    storage.remove.reset_mock()
    assert await run_one(db, storage, _publish, SystemClock().now())
    storage.remove.assert_called_once_with(f"incoming/{asset.upload_id}")
    await apply_once(db, "chat-media", receive_result, await latest(db, EVENTS))
    async with db.begin() as session:
        await receive_command(session, cmd)
        await receive_result(session, result)
        asset = await session.get(AssetRow, identifier)
        assert asset and asset.status == "attached" and asset.input_removed and not asset.removed
    assert not await run_one(db, storage, _publish, SystemClock().now())
    assert not await reconcile(db, SystemClock().now())


@pytest.mark.parametrize("expired", [False, True])
async def test_late_result_is_not_bindable(
    registry: tuple[Database, UUID], monkeypatch: pytest.MonkeyPatch, expired: bool
) -> None:
    db, identifier = registry
    cmd = await process(db, identifier)
    storage = MagicMock(spec=Storage)
    storage.get.return_value = picture()
    monkeypatch.setattr(processing, "_scan", lambda _: None)
    assert await run_one(db, storage, _publish, SystemClock().now())
    result = await latest(db, EVENTS)
    async with db.begin() as session:
        asset = await session.get(AssetRow, identifier)
        assert asset
        if expired:
            asset.created_at -= timedelta(days=2)
        else:
            asset.status = "cancelled"
    await apply_once(db, "chat-media", receive_result, result)
    cleanup = await latest(db, COMMANDS)
    assert cleanup.kind == "media.delete"
    assert cleanup.payload["private"] and cleanup.payload["incoming"] is expired
    await apply_once(db, "media", receive_command, cleanup)
    storage.remove.reset_mock()
    assert await run_one(db, storage, _publish, SystemClock().now())
    storage.remove.assert_has_calls(
        [call(f"objects/{identifier}/{variant}") for variant in ("source", "content", "preview")]
    )
    assert storage.remove.call_count == 3 + int(expired)
    await apply_once(db, "chat-media", receive_result, await latest(db, EVENTS))
    async with db.begin() as session:
        await receive_command(session, cmd)
        asset = await session.get(AssetRow, identifier)
        job = await session.get(MediaJob, identifier)
        assert asset and asset.removed and asset.status == ("expired" if expired else "cancelled")
        assert not asset.content_type and job and job.available_at is None


@pytest.mark.parametrize("delete_in_flight", [False, True])
async def test_expired_decoder_writes_after_private_cleanup(
    registry: tuple[Database, UUID], monkeypatch: pytest.MonkeyPatch, delete_in_flight: bool
) -> None:
    db, identifier = registry
    cmd = await process(db, identifier)
    clock = SystemClock()
    storage = MagicMock(spec=Storage)
    monkeypatch.setattr(processing, "_scan", lambda _: None)
    loop = asyncio.get_running_loop()
    reading, deleting = asyncio.Event(), asyncio.Event()
    finish_read, finish_delete = threading.Event(), threading.Event()
    keys: set[str] = set()

    def read(key: str, size: int) -> bytes:
        loop.call_soon_threadsafe(reading.set)
        assert finish_read.wait(timeout=10)
        return picture()

    def remove(key: str) -> None:
        keys.discard(key)
        if delete_in_flight and key.startswith("incoming/"):
            loop.call_soon_threadsafe(deleting.set)
            assert finish_delete.wait(timeout=10)

    storage.get.side_effect = read
    storage.put.side_effect = lambda key, data, mime: keys.add(key)
    storage.remove.side_effect = remove
    async with asyncio.timeout(10), asyncio.TaskGroup() as workers:
        decoder = workers.create_task(run_one(db, storage, _publish, clock.now()))
        try:
            await reading.wait()
            async with db.begin() as session:
                asset = await session.get(AssetRow, identifier)
                assert asset
                asset.status = "cancelled"
            await apply_once(db, "media", receive_command, await latest(db, COMMANDS))
            # Another replica takes over after the stalled decoder's lease expires.
            assert await run_one(db, storage, _publish, clock.now() + timedelta(minutes=16))
            await apply_once(db, "chat-media", receive_result, await latest(db, EVENTS))
            async with db.begin() as session:
                asset = await session.get(AssetRow, identifier)
                assert asset and asset.removed
                asset.created_at -= timedelta(minutes=12)
            assert await reconcile(db, clock.now()) == 1
            staging = await latest(db, COMMANDS)
            assert staging.payload["incoming"] and not staging.payload["private"]
            await apply_once(db, "media", receive_command, staging)
            cleanup = workers.create_task(run_one(db, storage, _publish, clock.now()))
            if delete_in_flight:
                await deleting.wait()
            else:
                assert await cleanup
            async with db.begin() as session:
                before = await session.get(MediaJob, identifier)
                assert before and bool(before.lease) == delete_in_flight
            finish_read.set()
            assert await decoder
            assert f"objects/{identifier}/content" in keys
            async with db.begin() as session:
                job = await session.get(MediaJob, identifier)
                assert job and job.kind == "media.delete"
                assert job.lease == before.lease and (
                    not job.lease or job.available_at == before.available_at
                )
                # Another command must not lose the request for a second pass.
                await receive_command(session, staging)
        finally:
            finish_read.set()
            finish_delete.set()
    assert await run_one(db, storage, _publish, clock.now())
    assert not keys and not await run_one(db, storage, _publish, clock.now())
    event = await latest(db, EVENTS)
    assert event.kind == "media.deleted"
    assert event.payload == {
        "upload_id": cmd.payload["upload_id"],
        "private": True,
        "incoming": True,
    }

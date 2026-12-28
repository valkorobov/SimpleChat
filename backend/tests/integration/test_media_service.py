"""Use real PostgreSQL transactions, but pump Kafka envelopes in process."""

import asyncio
import threading
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, call
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, select

from simplechat.bootstrap import media as worker
from simplechat.bootstrap import transport
from simplechat.bootstrap.media import (
    COMMANDS,
    EVENTS,
    _publish,
    receive_command,
    receive_result,
    reconcile,
)
from simplechat.bootstrap.transport import Database, Event, Outbox, apply_once
from simplechat.media.infrastructure import processing
from simplechat.media.infrastructure.jobs import run_one
from simplechat.media.infrastructure.persistence.models import AssetRow, MediaJob
from simplechat.media.infrastructure.storage import Storage
from simplechat.shared import telemetry
from simplechat.shared.runtime import SystemClock
from tests.integration.test_media import picture

pytestmark = pytest.mark.integration


@pytest.fixture
async def registry(cluster):
    db = cluster.database("chat")
    now = SystemClock().now()
    identifier = uuid4()
    async with db.begin() as session:
        session.add(
            AssetRow(
                id=identifier,
                upload_id=uuid4(),
                owner_id=uuid4(),
                kind="avatar",
                name="private-name.JPG",
                size=len(picture()),
                mime="image/jpeg",
                created_at=now,
                available_at=now,
                status="pending",
            )
        )
    return db, cluster.database("media"), identifier


async def latest(db: Database, topic: str) -> Event:
    async with db.begin() as session:
        row = await session.scalar(
            select(Outbox).where(Outbox.topic == topic).order_by(Outbox.id.desc())
        )
        assert row
        return Event(row.event_id, topic, row.key, row.kind, row.payload, row.created_at)


async def process(db: Database, media: Database, identifier: UUID) -> Event:
    async with db.begin() as session:
        row = await session.get(AssetRow, identifier)
        assert row
        row.status = "processing"
    cmd = await latest(db, COMMANDS)
    assert cmd.kind == "media.process"
    assert cmd.payload["suffix"] == ".jpg" and "private-name" not in str(cmd.payload)
    await apply_once(media, "media", receive_command, cmd)
    await apply_once(media, "media", receive_command, cmd)
    return cmd


@pytest.mark.parametrize("local", [True, False])
async def test_worker_wakes_after_commit_during_an_empty_poll(cluster, monkeypatch, local):
    database = cluster.database("media")
    storage = MagicMock(spec=Storage)
    wakes = MagicMock()
    idle, committed, drained = asyncio.Event(), asyncio.Event(), asyncio.Event()
    payload = {"upload_id": str(uuid4()), "private": False, "incoming": True}
    command = Event(uuid4(), COMMANDS, uuid4(), "media.delete", payload, SystemClock().now())

    async def consume(group, topics, handle):
        assert group == "media" and topics == [COMMANDS]
        await idle.wait()
        if local:
            await handle(command)
        else:
            # A different replica commits. The local duplicate carries no signal.
            await apply_once(database, "media", receive_command, command)
        await handle(command)
        committed.set()

    async def poll(*args, on_idle):
        async def pause(deadline):
            if committed.is_set():
                drained.set()
            else:
                # The command commits between the SELECT and the actual wait.
                idle.set()
                await committed.wait()
            await on_idle(deadline)

        return await run_one(*args, on_idle=pause)

    monkeypatch.setattr(transport, "consume", consume)
    monkeypatch.setattr(telemetry.metrics, "queue_wakes", wakes)
    monkeypatch.setattr(worker, "run_one", poll)
    monkeypatch.setattr(worker, "RECHECK_SECONDS", 60 if local else 0.05)
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        task = tasks.create_task(worker.run_media(database, storage))
        await drained.wait()
        task.cancel()
    wakes.add.assert_called_once_with(
        1, {"queue": "media", "source": "signal" if local else "timer"}
    )
    storage.remove.assert_called_once_with(f"incoming/{payload['upload_id']}")
    assert (await latest(database, EVENTS)).kind == "media.deleted"


async def test_only_newly_ready_media_jobs_wake_after_commit(cluster, monkeypatch):
    database = cluster.database("media")
    ready = asyncio.Event()
    payload = {"upload_id": str(uuid4()), "private": False, "incoming": True}
    command = Event(uuid4(), COMMANDS, uuid4(), "media.delete", payload, SystemClock().now())
    schedule = worker.schedule

    def abort(session):
        assert not ready.is_set()
        raise RuntimeError("abort")

    async def rollback(session, *args):
        assert await schedule(session, *args)
        event.listen(session.sync_session, "before_commit", abort)
        return True

    with monkeypatch.context() as patch:
        patch.setattr(worker, "schedule", rollback)
        with pytest.raises(RuntimeError, match="abort"):
            await worker._accept(database, ready, command)
    assert not ready.is_set()
    await worker._accept(database, ready, command)
    assert ready.is_set()
    ready.clear()
    await worker._accept(database, ready, replace(command, event_id=uuid4()))
    assert not ready.is_set()

    assert await run_one(database, MagicMock(spec=Storage), _publish, SystemClock().now())
    result = await latest(database, EVENTS)
    # A fresh command for a finished deletion only republishes its result.
    await worker._accept(database, ready, replace(command, event_id=uuid4()))
    assert (await latest(database, EVENTS)).event_id != result.event_id
    assert not ready.is_set()

    private = replace(command, event_id=uuid4(), payload=payload | {"private": True})
    await worker._accept(database, ready, private)
    assert ready.is_set()
    ready.clear()
    async with database.begin() as session:
        job = await session.get(MediaJob, command.key)
        job.lease = uuid4()
        job.available_at = SystemClock().now() + timedelta(minutes=15)
    await worker._accept(database, ready, replace(private, event_id=uuid4()))
    assert not ready.is_set()


async def test_locked_job_is_skipped_when_finding_next_retry(cluster):
    database = cluster.database("media")
    engine = cluster.engines["media"].sync_engine
    store = MagicMock(spec=Storage)
    now = SystemClock().now()
    due = now + timedelta(milliseconds=250)
    key = uuid4()
    async with database.begin() as session:
        for id_, when in ((key, now), (uuid4(), due), (uuid4(), now + timedelta(minutes=15))):
            session.add(
                MediaJob(
                    id=id_,
                    kind="media.delete",
                    payload={"upload_id": str(uuid4()), "private": False, "incoming": True},
                    available_at=when,
                )
            )
    idle = AsyncMock()
    queries = MagicMock()
    async with database.begin() as lock:
        await lock.get(MediaJob, key, with_for_update=True)
        event.listen(engine, "before_cursor_execute", queries)
        try:
            assert not await run_one(database, store, _publish, now, on_idle=idle)
        finally:
            event.remove(engine, "before_cursor_execute", queries)
        queries.assert_called_once()
        idle.assert_awaited_once_with(due)
        assert await run_one(database, store, _publish, due)
    assert await run_one(database, store, _publish, due)
    assert store.remove.call_count == 2


async def test_ready_cleanup_and_replay(
    registry: tuple[Database, Database, UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    db, media, identifier = registry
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

    cmd = await process(db, media, identifier)
    assert await run_one(media, storage, _publish, SystemClock().now())
    result = await latest(media, EVENTS)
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
    await apply_once(media, "media", receive_command, cleanup)
    storage.remove.reset_mock()
    assert await run_one(media, storage, _publish, SystemClock().now())
    storage.remove.assert_called_once_with(f"incoming/{asset.upload_id}")
    await apply_once(db, "chat-media", receive_result, await latest(media, EVENTS))
    async with media.begin() as session:
        await receive_command(session, cmd)
    async with db.begin() as session:
        await receive_result(session, result)
        asset = await session.get(AssetRow, identifier)
        assert asset and asset.status == "attached" and asset.input_removed and not asset.removed
    assert not await run_one(media, storage, _publish, SystemClock().now())
    assert not await reconcile(db, SystemClock().now())


@pytest.mark.parametrize("expired", [False, True])
async def test_late_result_is_not_bindable(
    registry: tuple[Database, Database, UUID], monkeypatch: pytest.MonkeyPatch, expired: bool
) -> None:
    db, media, identifier = registry
    cmd = await process(db, media, identifier)
    storage = MagicMock(spec=Storage)
    storage.get.return_value = picture()
    monkeypatch.setattr(processing, "_scan", lambda _: None)
    assert await run_one(media, storage, _publish, SystemClock().now())
    result = await latest(media, EVENTS)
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
    await apply_once(media, "media", receive_command, cleanup)
    storage.remove.reset_mock()
    assert await run_one(media, storage, _publish, SystemClock().now())
    storage.remove.assert_has_calls(
        [call(f"objects/{identifier}/{variant}") for variant in ("source", "content", "preview")]
    )
    assert storage.remove.call_count == 3 + int(expired)
    await apply_once(db, "chat-media", receive_result, await latest(media, EVENTS))
    async with media.begin() as session:
        await receive_command(session, cmd)
    async with db.begin() as session:
        asset = await session.get(AssetRow, identifier)
        assert asset and asset.removed and asset.status == ("expired" if expired else "cancelled")
        assert not asset.content_type
    async with media.begin() as session:
        job = await session.get(MediaJob, identifier)
        assert job and job.available_at is None


@pytest.mark.parametrize("delete_in_flight", [False, True])
async def test_expired_decoder_writes_after_private_cleanup(
    registry: tuple[Database, Database, UUID],
    monkeypatch: pytest.MonkeyPatch,
    delete_in_flight: bool,
) -> None:
    db, media, identifier = registry
    cmd = await process(db, media, identifier)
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
        decoder = workers.create_task(run_one(media, storage, _publish, clock.now()))
        try:
            await reading.wait()
            async with db.begin() as session:
                asset = await session.get(AssetRow, identifier)
                assert asset
                asset.status = "cancelled"
            await apply_once(media, "media", receive_command, await latest(db, COMMANDS))
            # Another replica takes over after the stalled decoder's lease expires.
            assert await run_one(media, storage, _publish, clock.now() + timedelta(minutes=16))
            await apply_once(db, "chat-media", receive_result, await latest(media, EVENTS))
            async with db.begin() as session:
                asset = await session.get(AssetRow, identifier)
                assert asset and asset.removed
                asset.created_at -= timedelta(minutes=12)
            assert await reconcile(db, clock.now()) == 1
            staging = await latest(db, COMMANDS)
            assert staging.payload["incoming"] and not staging.payload["private"]
            await apply_once(media, "media", receive_command, staging)
            cleanup = workers.create_task(run_one(media, storage, _publish, clock.now()))
            if delete_in_flight:
                await deleting.wait()
            else:
                assert await cleanup
            async with media.begin() as session:
                before = await session.get(MediaJob, identifier)
                assert before and bool(before.lease) == delete_in_flight
            finish_read.set()
            assert await decoder
            assert f"objects/{identifier}/content" in keys
            async with media.begin() as session:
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
    assert await run_one(media, storage, _publish, clock.now())
    assert not keys and not await run_one(media, storage, _publish, clock.now())
    event = await latest(media, EVENTS)
    assert event.kind == "media.deleted"
    assert event.payload == {
        "upload_id": cmd.payload["upload_id"],
        "private": True,
        "incoming": True,
    }


@pytest.mark.parametrize("missing_preview", [True, False])
async def test_forward_cleanup_after_partial_copy_or_expiry(
    registry: tuple[Database, Database, UUID], missing_preview: bool
) -> None:
    db, media, identifier = registry
    source = uuid4()
    async with db.begin() as session:
        asset = await session.get(AssetRow, identifier)
        assert asset
        asset.kind = "photo"
        asset.input_removed = True
        asset.content_size = 100
        asset.has_preview = True
        asset.forward_key = uuid4()
        asset.forward_digest = bytes(32)
        asset.copy_from = source
        asset.status = "processing"
    cmd = await latest(db, COMMANDS)
    assert cmd.kind == "media.copy" and cmd.key == identifier
    store = MagicMock(spec=Storage)
    store.size.side_effect = lambda key: (
        None if missing_preview and key.endswith("/preview") else 100
    )
    await apply_once(media, "media", receive_command, cmd)
    assert await run_one(media, store, _publish, SystemClock().now())
    result = await latest(media, EVENTS)
    assert result.kind == ("media.rejected" if missing_preview else "media.copied")
    if not missing_preview:
        # A late success cannot bring an expired preparation back to life.
        assert await reconcile(db, SystemClock().now() + timedelta(minutes=16)) == 1
    await apply_once(db, "chat-media", receive_result, result)
    cleanup = await latest(db, COMMANDS)
    assert cleanup.kind == "media.delete" and cleanup.payload["private"]
    await apply_once(media, "media", receive_command, cleanup)
    assert await run_one(media, store, _publish, SystemClock().now())
    store.remove.assert_any_call(f"objects/{identifier}/content")
    store.remove.assert_any_call(f"objects/{identifier}/preview")
    async with media.begin() as session:
        await receive_command(session, cmd)
    assert not await run_one(media, store, _publish, SystemClock().now())
    async with db.begin() as session:
        await receive_result(session, result)
        asset = await session.get(AssetRow, identifier)
        assert asset and asset.status in ("rejected", "expired")

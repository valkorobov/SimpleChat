"""Chat outbox, attachment state and reconciliation with Media v1 results.

The Go suite exercises the durable queue, leases and object processing. Test
Chat independently here, including results arriving after cancellation.
"""

from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from simplechat.bootstrap.media import EVENTS, receive_result, reconcile
from simplechat.bootstrap.transport import Database, Event, Outbox, apply_once
from simplechat.media.infrastructure.persistence.models import AssetRow
from simplechat.shared.runtime import SystemClock

pytestmark = pytest.mark.integration
COMMANDS = "media.commands.v1"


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
                size=123,
                mime="image/jpeg",
                created_at=now,
                available_at=now,
                status="pending",
            )
        )
    return db, identifier


async def latest(db: Database) -> Event:
    async with db.begin() as session:
        row = await session.scalar(
            select(Outbox).where(Outbox.topic == COMMANDS).order_by(Outbox.id.desc())
        )
        assert row
        return Event(row.event_id, COMMANDS, row.key, row.kind, row.payload, row.created_at)


def result(command: Event, kind: str, **fields) -> Event:
    return Event(
        uuid4(),
        EVENTS,
        command.key,
        kind,
        {"upload_id": command.payload["upload_id"], **fields},
        SystemClock().now(),
    )


async def prepare(db: Database, identifier: UUID) -> Event:
    async with db.begin() as session:
        row = await session.get(AssetRow, identifier)
        assert row
        row.status = "processing"
    cmd = await latest(db)
    assert cmd.kind == "media.process"
    assert cmd.payload["suffix"] == ".jpg" and "private-name" not in str(cmd.payload)
    return result(
        cmd,
        "media.ready",
        digest="a" * 64,
        content_type="image/jpeg",
        content_size=200,
        has_preview=True,
        width=512,
        height=512,
        duration=None,
    )


async def acknowledge_cleanup(db: Database, *, private: bool, incoming: bool) -> None:
    cmd = await latest(db)
    assert cmd.kind == "media.delete"
    assert cmd.payload["private"] is private and cmd.payload["incoming"] is incoming
    deleted = result(cmd, "media.deleted", private=private, incoming=incoming)
    await apply_once(db, "chat-media", receive_result, deleted)


async def test_ready_cleanup_and_replay(registry) -> None:
    db, identifier = registry
    async with db() as session:
        row = await session.get(AssetRow, identifier)
        assert row
        row.status = "processing"
        await session.flush()
        await session.rollback()
    async with db.begin() as session:
        assert await session.scalar(select(Outbox).where(Outbox.topic == COMMANDS)) is None

    ready = await prepare(db, identifier)
    await apply_once(db, "chat-media", receive_result, ready)
    async with db.begin() as session:
        asset = await session.get(AssetRow, identifier)
        assert asset and asset.status == "ready" and asset.content_type == "image/jpeg"
        assert asset.width == asset.height == 512
        asset.status = "attached"
    assert not await reconcile(db, SystemClock().now())
    async with db.begin() as session:
        asset = await session.get(AssetRow, identifier)
        assert asset
        asset.created_at -= timedelta(minutes=12)
    assert await reconcile(db, SystemClock().now()) == 1
    await acknowledge_cleanup(db, private=False, incoming=True)
    await apply_once(db, "chat-media", receive_result, ready)
    async with db.begin() as session:
        await receive_result(session, ready)
        asset = await session.get(AssetRow, identifier)
        assert asset and asset.status == "attached" and asset.input_removed and not asset.removed
    assert not await reconcile(db, SystemClock().now())


@pytest.mark.parametrize("expired", [False, True])
async def test_late_result_is_not_bindable(registry, expired: bool) -> None:
    db, identifier = registry
    ready = await prepare(db, identifier)
    async with db.begin() as session:
        asset = await session.get(AssetRow, identifier)
        assert asset
        if expired:
            asset.created_at -= timedelta(days=2)
        else:
            asset.status = "cancelled"
    await apply_once(db, "chat-media", receive_result, ready)
    await acknowledge_cleanup(db, private=True, incoming=expired)
    async with db.begin() as session:
        await receive_result(session, ready)
        asset = await session.get(AssetRow, identifier)
        assert asset and asset.removed and asset.status == ("expired" if expired else "cancelled")
        assert not asset.content_type
        if not expired:
            asset.created_at -= timedelta(minutes=12)
    if not expired:
        assert await reconcile(db, SystemClock().now()) == 1
        await acknowledge_cleanup(db, private=False, incoming=True)


@pytest.mark.parametrize("missing_preview", [True, False])
async def test_forward_cleanup_after_partial_copy_or_expiry(
    registry, missing_preview: bool
) -> None:
    db, identifier = registry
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
    cmd = await latest(db)
    assert cmd.kind == "media.copy" and cmd.key == identifier
    assert cmd.payload["source_id"] == str(source) and cmd.payload["preview"]
    if missing_preview:
        event = result(cmd, "media.rejected", reason="copy_missing")
    else:
        # A late success cannot bring an expired preparation back to life.
        assert await reconcile(db, SystemClock().now() + timedelta(minutes=16)) == 1
        event = result(cmd, "media.copied")
    await apply_once(db, "chat-media", receive_result, event)
    await acknowledge_cleanup(db, private=True, incoming=False)
    async with db.begin() as session:
        await receive_result(session, event)
        asset = await session.get(AssetRow, identifier)
        assert (
            asset
            and asset.removed
            and asset.status == ("rejected" if missing_preview else "expired")
        )

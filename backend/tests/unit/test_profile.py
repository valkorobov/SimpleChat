from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest

from simplechat.bootstrap import dead_letters, profile, realtime, replay, transport
from simplechat.bootstrap import directory as chat
from simplechat.identity.application.ports.inbound import PublishedProfile
from simplechat.shared.errors import AppError
from simplechat.sync.domain import UserChange

CARD = PublishedProfile(UUID(int=1), "alice", "Alice", 3)


async def test_python_replay_refuses_the_go_profile_group(monkeypatch):
    monkeypatch.setenv("SIMPLECHAT_SERVICE", "profile")
    with pytest.raises(ValueError, match="Wrong service"):
        await replay.run("replay", "profile.directory.v1", 0, 0)


def test_chat_rejects_a_repeated_profile_cursor():
    with pytest.raises(ValueError, match="Unordered profile page"):
        profile.page([asdict(CARD)], CARD.account_id)


def test_chat_rejects_an_invalid_profile_version():
    row = asdict(replace(CARD, profile_version=0))
    row.pop("account_id")
    event = transport.Event(
        uuid4(), "identity.events.v1", CARD.account_id, "profile.changed", row, datetime.now(UTC)
    )
    with pytest.raises(dead_letters.InvalidRecord):
        profile.record(event)


async def test_realtime_only_invalidates_the_owner_on_a_profile_update():
    runtime = AsyncMock()
    event = transport.Event(
        uuid4(), "identity.events.v1", CARD.account_id, "profile.changed", {}, datetime.now(UTC)
    )
    await realtime.forward(runtime, replace(event, payload={"profile_version": 1}))
    runtime.publish.assert_not_awaited()
    await realtime.forward(runtime, replace(event, payload={"profile_version": 2}))
    runtime.publish.assert_awaited_once_with(UserChange(CARD.account_id))


async def test_manual_replay_opens_pool_and_reuses_versioned_consumer(monkeypatch):
    pool_open = False

    @asynccontextmanager
    async def pool():
        nonlocal pool_open
        pool_open = True
        try:
            yield
        finally:
            pool_open = False

    async def source(service, path, body):
        assert pool_open and body == {"ids": {CARD.account_id}}
        return [asdict(CARD)]

    engine = MagicMock(dispose=AsyncMock())
    engine.connect.return_value.__aenter__.return_value.scalar = AsyncMock(return_value="chat")
    monkeypatch.setattr(replay, "database_url", lambda: "test")
    monkeypatch.setattr(replay, "create_async_engine", lambda *args, **kwargs: engine)
    monkeypatch.setattr(transport, "http_pool", pool)
    monkeypatch.setattr(chat, "post", source)
    claim = AsyncMock()
    monkeypatch.setattr(transport, "apply_once", claim)
    event = transport.Event(
        uuid4(), "identity.events.v1", CARD.account_id, "profile.changed", {}, datetime.now(UTC)
    )
    await replay.apply(chat.GROUP, event)
    resolved = claim.await_args.args[-1]
    assert claim.await_args.args[1] == chat.GROUP
    assert resolved.event_id == event.event_id and resolved.payload["profile_version"] == 3
    assert not pool_open
    engine.dispose.assert_awaited_once()


async def test_chat_legacy_event_requires_authoritative_snapshot_before_claim(monkeypatch):
    event = transport.Event(
        uuid4(), "identity.events.v1", CARD.account_id, "profile.changed", {}, datetime.now(UTC)
    )
    claim = AsyncMock()
    post = AsyncMock(return_value=[asdict(replace(CARD, account_id=uuid4()))])
    monkeypatch.setattr(transport, "apply_once", claim)
    monkeypatch.setattr(chat, "post", post)
    await chat.receive(None, replace(event, kind="session.revoked"))
    post.assert_not_awaited()
    with pytest.raises(ConnectionError):
        await chat.receive(None, event)
    claim.assert_not_awaited()


async def test_chat_partial_member_snapshot_fails_before_using_stale_profiles(monkeypatch):
    session = MagicMock()
    session.in_transaction.return_value = False
    monkeypatch.setattr(chat, "post", AsyncMock(return_value=[asdict(CARD)]))
    with pytest.raises(AppError, match="service_unavailable"):
        await chat.Directory(session).refresh_members({CARD.account_id, uuid4()})
    session.begin.assert_not_called()

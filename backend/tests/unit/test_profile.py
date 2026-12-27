import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI

from simplechat.bootstrap import directory as chat
from simplechat.bootstrap import profile, realtime, replay, transport
from simplechat.identity.api.http import make_router
from simplechat.profile.application import Directory, Entry
from simplechat.profile.infrastructure.persistence import SqlProjection
from simplechat.shared.errors import AppError
from simplechat.sync.domain import UserChange

CARD = Entry(UUID(int=1), "alice", "Alice", 3)


async def test_profile_public_contract_matches_rollback_routes():
    def unused():
        raise AssertionError

    before, after = FastAPI(), FastAPI()
    before.include_router(make_router(unused, unused, include_profiles=True), prefix="/v1")
    after.include_router(profile.router(unused, unused), prefix="/v1")
    paths = after.openapi()["paths"]
    assert set(paths) == {"/v1/me", "/v1/profiles/by-username/{username}"}
    for path in paths:
        assert paths[path] == before.openapi()["paths"][path]


async def test_projection_outage_uses_authoritative_source(monkeypatch):
    @asynccontextmanager
    async def unavailable():
        raise ConnectionError
        yield

    post = AsyncMock(return_value=asdict(CARD))
    monkeypatch.setattr(transport, "post", post)
    reader = profile.PublicReader(Directory(profile.Identity(), SqlProjection(unavailable)))
    assert (await reader.find_profile("@AliCe")).account_id == CARD.account_id
    post.assert_awaited_once_with("identity", "/internal/profiles/lookup", {"username": "alice"})
    assert asdict(await reader.me(CARD.account_id)) == {
        "account_id": CARD.account_id,
        "username": "alice",
        "display_name": "Alice",
    }
    post.return_value = asdict(replace(CARD, account_id=uuid4()))
    with pytest.raises(AppError, match="service_unavailable"):
        await reader.me(CARD.account_id)
    post.side_effect = AppError("profile_not_found", 404)
    with pytest.raises(AppError, match="profile_not_found"):
        await reader.find_profile("missing")


async def test_cached_identity_never_authorizes_a_handle_or_self_read():
    source, projection = AsyncMock(), AsyncMock()
    projection.cached.return_value = CARD
    reader = Directory(source, projection)
    source.lookup.side_effect = AppError("service_unavailable", 503)
    for key in (CARD.username, CARD.account_id):
        with pytest.raises(AppError, match="service_unavailable"):
            await reader.lookup(key)
    projection.cached.assert_not_awaited()


async def test_realtime_only_invalidates_the_owner_on_a_profile_update():
    runtime = AsyncMock()
    event = transport.Event(
        uuid4(), "identity.events.v1", CARD.account_id, "profile.changed", {}, datetime.now(UTC)
    )
    await realtime.forward(runtime, replace(event, payload={"profile_version": 1}))
    runtime.publish.assert_not_awaited()
    await realtime.forward(runtime, replace(event, payload={"profile_version": 2}))
    runtime.publish.assert_awaited_once_with(UserChange(CARD.account_id))


async def test_legacy_event_resolved_before_claim_and_skips_foreign_events(monkeypatch):
    event = transport.Event(
        uuid4(), "identity.events.v1", CARD.account_id, "profile.changed", {}, datetime.now(UTC)
    )
    post = AsyncMock(return_value=asdict(CARD))
    claim = AsyncMock()
    monkeypatch.setattr(transport, "post", post)
    monkeypatch.setattr(transport, "apply_once", claim)
    await profile.receive(None, replace(event, kind="session.revoked"))
    post.assert_not_awaited()
    claim.assert_not_awaited()
    await profile.receive(None, event)
    post.assert_awaited_once_with(
        "identity", "/internal/profiles/lookup", {"account_id": CARD.account_id}
    )
    applied = claim.await_args.args[-1]
    assert applied.event_id == event.event_id and applied.payload["profile_version"] == 3
    claim.reset_mock()
    post.side_effect = AppError("service_unavailable", 503)
    with pytest.raises(ConnectionError):
        await profile.receive(None, event)
    claim.assert_not_awaited()


@pytest.mark.parametrize("role,group", [("profile", profile.GROUP), ("chat", chat.GROUP)])
async def test_manual_replay_opens_pool_and_reuses_versioned_consumer(monkeypatch, role, group):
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
        if role == "chat":
            assert pool_open and body == {"ids": {CARD.account_id}}
            return [asdict(CARD)]
        assert pool_open and body == {"account_id": CARD.account_id}
        return asdict(CARD)

    engine = MagicMock(dispose=AsyncMock())
    engine.connect.return_value.__aenter__.return_value.scalar = AsyncMock(return_value=role)
    monkeypatch.setattr(replay, "database_url", lambda: "test")
    monkeypatch.setattr(replay, "create_async_engine", lambda *args, **kwargs: engine)
    monkeypatch.setattr(transport, "http_pool", pool)
    monkeypatch.setattr(transport, "post", source)
    monkeypatch.setattr(chat, "post", source)
    claim = AsyncMock()
    monkeypatch.setattr(transport, "apply_once", claim)
    event = transport.Event(
        uuid4(), "identity.events.v1", CARD.account_id, "profile.changed", {}, datetime.now(UTC)
    )
    await replay.apply(group, event)
    resolved = claim.await_args.args[-1]
    assert claim.await_args.args[1] == group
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


async def test_bootstrap_waits_for_subscription_without_blocking_http(monkeypatch):
    subscribed = asyncio.Event()
    exported = asyncio.Event()

    async def consume(group, topics, handler, *, started):
        assert group == profile.GROUP
        await subscribed.wait()
        started.set()
        await asyncio.Event().wait()

    async def reconcile(self):
        assert subscribed.is_set()
        exported.set()

    monkeypatch.setattr(transport, "consume", consume)
    monkeypatch.setattr(Directory, "reconcile", reconcile)
    async with asyncio.timeout(2), profile.running(None):
        await asyncio.sleep(0)
        assert not exported.is_set()
        subscribed.set()
        await exported.wait()


async def test_reconciliation_resumes_from_start_and_checks_extra_rows():
    source, projection = AsyncMock(), AsyncMock()
    directory = Directory(source, projection)
    source.page.side_effect = [[CARD], ConnectionError()]
    with pytest.raises(ConnectionError):
        await directory.reconcile()
    source.page.side_effect = [[CARD], [], [CARD], []]
    projection.page.side_effect = [[CARD], []]
    await directory.reconcile()
    assert projection.merge.await_count == 2
    source.page.side_effect = [[], []]
    projection.page.side_effect = [[CARD]]
    with pytest.raises(ValueError, match="diverged"):
        await directory.reconcile()

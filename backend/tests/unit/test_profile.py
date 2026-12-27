import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI

from simplechat.bootstrap import profile, replay, transport
from simplechat.identity.api.http import make_router
from simplechat.profile.application import Directory, Entry
from simplechat.profile.infrastructure.persistence import SqlProjection
from simplechat.shared.errors import AppError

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
        assert pool_open and body == {"account_id": CARD.account_id}
        return asdict(CARD)

    engine = MagicMock(dispose=AsyncMock())
    engine.connect.return_value.__aenter__.return_value.scalar = AsyncMock(return_value="profile")
    monkeypatch.setattr(replay, "database_url", lambda: "test")
    monkeypatch.setattr(replay, "create_async_engine", lambda *args, **kwargs: engine)
    monkeypatch.setattr(transport, "http_pool", pool)
    monkeypatch.setattr(transport, "post", source)
    claim = AsyncMock()
    monkeypatch.setattr(transport, "apply_once", claim)
    event = transport.Event(
        uuid4(), "identity.events.v1", CARD.account_id, "profile.changed", {}, datetime.now(UTC)
    )
    await replay.apply(profile.GROUP, event)
    resolved = claim.await_args.args[-1]
    assert resolved.event_id == event.event_id and resolved.payload["profile_version"] == 3
    assert not pool_open
    engine.dispose.assert_awaited_once()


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

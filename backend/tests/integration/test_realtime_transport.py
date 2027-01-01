"""Use separate Redis names and channels even when test processes share a server."""

import asyncio
import os
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from simplechat.bootstrap.realtime import RemotePresence, forward
from simplechat.bootstrap.transport import Event
from simplechat.sync.application.ports.outbound import ResyncRequired
from simplechat.sync.domain import ChatChange, PresenceChange, UserChange
from simplechat.sync.infrastructure.redis_runtime import RedisRuntime
from tests.integration import test_api

api = test_api.api
admin = test_api.admin
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.getenv("SIMPLECHAT_TEST_REDIS_URL"), reason="Set SIMPLECHAT_TEST_REDIS_URL"
    ),
]


async def test_kafka_hint_reaches_every_replica_but_personal_signals_are_targeted() -> None:
    async with Redis.from_url(os.environ["SIMPLECHAT_TEST_REDIS_URL"], decode_responses=True) as db:
        channel = f"test:{uuid4()}"
        left, right = RedisRuntime(db, channel), RedisRuntime(db, channel)
        actor, peer, chat = uuid4(), uuid4(), uuid4()
        try:
            async with asyncio.timeout(5):
                await asyncio.gather(left.start(), right.start())
                with left.subscribe(actor) as a, right.subscribe(peer) as b:
                    now = datetime.now(UTC)
                    await forward(
                        left,
                        Event(uuid4(), "identity.events.v1", actor, "session.revoked", {}, now),
                    )
                    await db.publish(channel, f"presence:{peer}")
                    await forward(
                        left,
                        Event(uuid4(), "chat.events.v1", chat, "chat.changed", {"seq": 7}, now),
                    )
                    assert await a.get() == UserChange(actor)
                    assert await b.get() == PresenceChange(peer)
                    assert await a.get() == await b.get() == ChatChange(chat, 7)
                    await left.stop()
                    with pytest.raises(ResyncRequired):
                        await a.get()
        finally:
            await asyncio.gather(left.stop(), right.stop())


async def test_concurrent_leases_and_durable_last_seen(
    app, realtime_engine: AsyncEngine, admin: test_api.Session
) -> None:
    account = UUID(admin["profile"]["account_id"])
    first, second = uuid4(), uuid4()
    service = RemotePresence()
    assert all(await asyncio.gather(*(service.connect(account, sid) for sid in (first, second))))
    assert 0 < await app.redis.ttl(f"{app.prefix}socket:{first}") <= 30
    assert await service.renew({first, second, uuid4()}) == {first, second}
    await service.disconnect(first, lost=False)
    assert await service.renew({first, second}) == {second}
    assert await app.redis.zscore(app.prefix + "index", str(account)) is not None
    await service.disconnect(second, lost=True)
    assert await app.redis.zscore(app.prefix + "index", str(account)) is None

    # Delayed registrations cannot reopen a closed socket or advance the visit.
    visit = text("SELECT last_seen_at FROM account_presence WHERE account_id=:user")
    async with realtime_engine.connect() as conn:
        last = await conn.scalar(visit, {"user": account})
        assert last is not None
        assert not await service.connect(account, first)
        before_connect = uuid4()
        await service.disconnect(before_connect, lost=False)
        assert not await service.connect(account, before_connect)
        assert await conn.scalar(visit, {"user": account}) == last


async def test_go_presence_private_api_requires_own_credential_and_bounded_renewals(app) -> None:
    path = "/internal/presence/renew"
    key = os.environ["SIMPLECHAT_HEARTBEAT_RPC_KEY"]
    shared = os.environ["SIMPLECHAT_INTERNAL_TOKEN"]
    sid = str(uuid4())
    async with AsyncClient(
        transport=ASGITransport(app=app.apps["presence"]), base_url="http://presence"
    ) as client:
        for headers in ({}, {"x-internal-token": shared}):
            denied = await client.post(path, headers=headers, json={"ids": [sid]})
            assert denied.status_code == 403
        for ids in ([], [sid] * 501):
            rejected = await client.post(path, headers={"x-internal-token": key}, json={"ids": ids})
            assert rejected.status_code == 422

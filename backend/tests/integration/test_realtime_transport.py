"""Use separate Redis names and channels even when test processes share a server."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from simplechat.bootstrap.realtime import forward
from simplechat.bootstrap.transport import Event
from simplechat.sync.application.ports.outbound import ResyncRequired
from simplechat.sync.application.use_cases.presence import LEASE
from simplechat.sync.domain import ChatChange, PresenceChange, UserChange
from simplechat.sync.infrastructure.persistence.redis_presence import RedisPresence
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
                    await right.presence_changed({peer})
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


async def test_concurrent_leases_expiry_and_durable_last_seen(
    realtime_engine: AsyncEngine, admin: test_api.Session
) -> None:
    account = UUID(admin["profile"]["account_id"])
    now = datetime.now(UTC)
    later = now + timedelta(seconds=5)
    first, second = uuid4(), uuid4()
    prefix = f"test:{{{uuid4()}}}:"
    async with Redis.from_url(os.environ["SIMPLECHAT_TEST_REDIS_URL"], decode_responses=True) as db:
        store = RedisPresence(db, async_sessionmaker(realtime_engine), prefix)
        try:
            changes = await asyncio.gather(
                *(store.connect(account, socket, now, now - LEASE) for socket in (first, second))
            )
            assert sorted(changes) == [False, True]
            assert 0 < await db.ttl(f"{prefix}socket:{first}") <= LEASE.total_seconds()
            assert await store.renew_many({first, second, uuid4()}, now, now - LEASE) == {
                first,
                second,
            }
            assert not await store.disconnect(account, first, now, now - LEASE)
            assert not await store.renew(first, later, later - LEASE)
            assert await store.renew(second, later, later - LEASE)
            assert await store.snapshot({account}, later - LEASE) == {account: None}
            assert await store.disconnect(account, second, None, later - LEASE)
            assert await store.snapshot({account}, later - LEASE) == {account: later}

            # A process disappeared before disconnect. Even before Redis evicts
            # the socket key, the lease deadline must prevent resurrection.
            assert await store.connect(account, first, later, later - LEASE)
            assert not await store.renew(first, later + LEASE, later)
            assert await store.snapshot({account}, later) == {account: later}
            assert await store.expire(later) == (account, True)
            assert await store.expire(later) is None
        finally:
            keys = [key async for key in db.scan_iter(match=prefix + "*")]
            if keys:
                await db.delete(*keys)

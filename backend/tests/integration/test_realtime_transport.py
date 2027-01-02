"""Use separate Redis names and channels even when test processes share a server."""

import asyncio
import json
import os
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.integration import test_api
from tests.integration.go_service import PresenceRPC
from tests.integration.test_groups import account
from tests.integration.test_presence import online

api = test_api.api
admin = test_api.admin
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.getenv("SIMPLECHAT_TEST_REDIS_URL"), reason="Set SIMPLECHAT_TEST_REDIS_URL"
    ),
]


users = test_api.users


async def test_redis_hints_reach_every_replica_but_personal_signals_are_targeted(app, api, users):
    alice, bob = users
    chat = await test_api.open_direct(api, alice, bob)
    channel = app.prefix + "channel"
    async with (
        app.second_realtime() as second,
        online(app, api, alice) as a,
        online(second, api, bob) as b,
    ):
        await app.redis.publish(channel, "user:" + account(alice))
        await app.redis.publish(channel, "presence:" + account(bob))
        await app.redis.publish(channel, f"{chat['chat_id']}:7")
        assert json.loads((await a.get())["text"]) == {"type": "user.changed", "v": 1}
        assert json.loads((await b.get())["text"]) == {"type": "presence.changed", "v": 1}
        for queue in (a, b):
            assert json.loads((await queue.get())["text"]) == {
                "type": "chat.changed",
                "v": 1,
                "chat_id": chat["chat_id"],
                "last_event_seq": "7",
            }


async def test_concurrent_leases_and_durable_last_seen(
    app, realtime_engine: AsyncEngine, admin: test_api.Session
) -> None:
    account = UUID(admin["profile"]["account_id"])
    first, second = uuid4(), uuid4()
    service = PresenceRPC(app)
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

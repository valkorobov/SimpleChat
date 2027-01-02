import asyncio
import json
from contextlib import asynccontextmanager
from time import time
from uuid import UUID, uuid4

import pytest

from tests.integration import test_api
from tests.integration.test_api import auth, open_direct, send_for_read
from tests.integration.test_groups import account, group, join
from tests.socket_client import web_socket

pytestmark = pytest.mark.integration
api = test_api.api
admin = test_api.admin
users = test_api.users


@pytest.fixture(autouse=True)
def enable(monkeypatch):
    monkeypatch.setenv("SIMPLECHAT_TYPING", "1")


@asynccontextmanager
async def connect(app, api, user, enabled=True):
    ticket = (await api.post("sessions/ws-tickets", headers=auth(user))).json()["ticket"]
    frames = asyncio.Queue()
    async with web_socket(app, ticket, typing=enabled, frames=frames) as events:
        assert json.loads((await events.get())["text"]) == (
            {"v": 1, "type": "ready"} | ({"typing": True} if enabled else {})
        )

        def emit(chat, active=True, **extra):
            data = dict(
                v=1,
                type="typing",
                chat_id=chat["chat_id"],
                membership_id=chat["membership_id"],
                active=active,
                **extra,
            )
            frames.put_nowait({"type": "websocket.receive", "text": json.dumps(data)})

        yield emit, events


async def test_two_replicas_route_only_the_peer_and_keep_sources_separate(app, api, users, admin):
    alice, bob = users
    chat = await open_direct(api, alice, bob)
    await send_for_read(api, alice, chat)
    async with (
        app.second_realtime() as other,
        connect(app, api, bob) as (_, incoming),
        connect(app, api, bob, False) as (_, old),
        connect(app, api, admin) as (_, unrelated),
        connect(other, api, alice) as (first, own),
        connect(app, api, alice) as (second, tab),
    ):

        async def receive(active=True):
            event = json.loads((await incoming.get())["text"])
            assert event == {
                "v": 1,
                "type": "typing",
                "chat_id": chat["chat_id"],
                "active": active,
                "source": str(UUID(event["source"])),
            }
            return event["source"]

        first(chat)
        a = await receive()
        second(chat)
        b = await receive()
        assert a != b
        first(chat, False)
        assert await receive(False) == a
        second(chat)
        assert await receive() == b
        first(chat)
        assert await receive() != a
        assert all(q.empty() for q in (old, unrelated, own, tab))

        async with connect(other, api, alice) as (closing, _):
            closing(chat)
            source = await receive()
        assert await receive(False) == source
        second(chat)
        assert await receive() == b


async def test_hidden_for_groups_empty_direct_wrong_membership_and_both_blocks(app, api, users):
    alice, bob = users
    room = await group(api, alice)
    await join(api, alice, room, bob)
    await send_for_read(api, alice, room)
    chat = await open_direct(api, alice, bob)
    async with connect(app, api, bob) as (_, events), connect(app, api, alice) as (emit, _):
        emit(room)
        emit(chat)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(events.get(), 0.25)
    await send_for_read(api, alice, chat)
    async with connect(app, api, bob) as (_, events), connect(app, api, alice) as (emit, _):
        emit(chat | {"membership_id": str(uuid4())})
        emit(chat)
        assert json.loads((await events.get())["text"])["type"] == "typing"
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(events.get(), 0.15)
    for blocker, target in [(alice, bob), (bob, alice)]:
        path = "blocks/" + account(target)
        assert (await api.put(path, headers=auth(blocker))).is_success
        async with connect(app, api, bob) as (_, events), connect(app, api, alice) as (emit, _):
            emit(chat)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(events.get(), 0.25)
        assert (await api.delete(path, headers=auth(blocker))).is_success


async def test_typing_rechecks_rights_after_publication(app, api, users):
    alice, bob = users
    chat = await open_direct(api, alice, bob)
    await send_for_read(api, alice, chat)
    channel = app.prefix + "channel"
    # Hold a real signal from the author until after the recipient blocks them.
    async with connect(app, api, alice) as (emit, _), app.redis.pubsub() as subscription:
        await subscription.subscribe(channel)
        emit(chat)
        async with asyncio.timeout(3):
            async for row in subscription.listen():
                if row["type"] == "message" and row["data"].startswith("typing:"):
                    signal = row["data"]
                    break
        path = "blocks/" + account(alice)
        assert (await api.put(path, headers=auth(bob))).is_success
        async with connect(app, api, bob) as (_, events):
            await app.redis.publish(channel, signal)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(events.get(), 0.3)
        assert (await api.delete(path, headers=auth(bob))).is_success
        async with connect(app, api, bob) as (_, events):
            original = json.loads(signal.removeprefix("typing:"))
            assert original["expires"] > time()
            await app.redis.publish(channel, signal)
            delivered = json.loads((await asyncio.wait_for(events.get(), 2))["text"])
            assert delivered["type"] == "typing" and delivered["source"] == original["source"]


async def test_typing_is_strict_and_opt_in(app, api, users):
    alice, bob = users
    chat = await open_direct(api, alice, bob)
    for enabled, extra in [
        (False, {}),
        (True, {"source": str(uuid4())}),
        (True, {"text": "private"}),
        (True, {"active": 1}),
    ]:
        async with connect(app, api, alice, enabled) as (emit, events):
            emit(chat, **extra)
            assert (await events.get())["code"] == 1008

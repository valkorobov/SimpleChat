"""Only existing unblocked direct contacts may observe foreground connections."""

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from simplechat.bootstrap.realtime import RemotePresence
from simplechat.main import create_app
from simplechat.sync.application.use_cases import presence
from tests.integration import test_api
from tests.integration.test_api import Session, auth, open_direct, send_for_read
from tests.integration.test_groups import account, group, items, join
from tests.socket_client import web_socket

pytestmark = pytest.mark.integration
api = test_api.api
admin = test_api.admin
users = test_api.users
alice_other_device = test_api.alice_other_device
HINT = {"v": 1, "type": "presence.changed"}


@asynccontextmanager
async def online(app: FastAPI, api: AsyncClient, user: Session, *, frames=None):
    ticket = (await api.post("sessions/ws-tickets", headers=auth(user))).raise_for_status().json()
    async with web_socket(app, ticket["ticket"], presence=True, frames=frames) as events:
        assert await event(events) == {"v": 1, "type": "ready", "presence": True}
        yield events


async def event(events):
    return json.loads((await events.get())["text"])


async def test_only_direct_peers_with_history_can_see_a_visit(
    app: FastAPI, api: AsyncClient, users: tuple[Session, Session], admin: Session
) -> None:
    alice, bob = users
    assert (await api.get("presence")).status_code == 401
    room = await group(api, alice)
    await join(api, alice, room, admin)
    await send_for_read(api, alice, room)
    direct = await open_direct(api, alice, bob)
    assert await items(api, alice, "presence") == []
    async with online(app, api, alice), online(app, api, admin), online(app, api, bob):
        assert await items(api, alice, "presence") == []
        assert await items(api, bob, "presence") == []
        assert await items(api, admin, "presence?account_id=" + account(alice)) == []
        await send_for_read(api, alice, direct)
        expected = [{"chat_id": direct["chat_id"], "online": True, "last_seen_at": None}]
        assert await items(api, bob, "presence") == await items(api, alice, "presence") == expected
        assert await items(api, admin, "presence") == []
        block = "blocks/" + account(alice)
        assert (await api.put(block, headers=auth(bob))).is_success
        assert await items(api, alice, "presence") == await items(api, bob, "presence") == []
    assert await items(api, alice, "presence") == await items(api, bob, "presence") == []
    assert (await api.delete(block, headers=auth(bob))).is_success
    response = (await api.get("presence", headers=auth(alice))).raise_for_status().json()
    [state] = response["items"]
    assert state["online"] is False
    assert datetime.fromisoformat(state["last_seen_at"]) <= datetime.fromisoformat(
        response["server_time"]
    )


async def test_first_and_last_connection_across_workers_tabs_and_sessions(
    app: FastAPI,
    api: AsyncClient,
    users: tuple[Session, Session],
    alice_other_device: Session,
    engine: AsyncEngine,
) -> None:
    alice, bob = users
    direct = await open_direct(api, alice, bob)
    await send_for_read(api, alice, direct)
    second_worker = create_app(app.cluster.config("realtime"))
    async with second_worker.router.lifespan_context(second_worker), online(app, api, bob) as peer:
        async with online(second_worker, api, alice):
            assert await event(peer) == HINT
            async with online(app, api, alice), online(app, api, alice_other_device):
                [state] = await items(api, bob, "presence")
                assert state["online"]
            [still] = await items(api, bob, "presence")
            assert still == state
            before = datetime.now(UTC)
        assert await event(peer) == HINT
        [offline] = await items(api, bob, "presence")
        assert not offline["online"] and before <= datetime.fromisoformat(offline["last_seen_at"])
        # A committed message is a barrier for unexpected duplicate hints.
        last = await send_for_read(api, alice, direct)
        assert (await event(peer))["last_event_seq"] == last == "2"
    async with engine.connect() as conn:
        assert not [key async for key in app.redis.scan_iter(match=app.prefix + "socket:*")]
        assert await conn.scalar(text("SELECT count(*) FROM chat_events")) == 2


async def test_presence_hints_do_not_reach_blocked_unrelated_or_legacy_sockets(
    app: FastAPI, api: AsyncClient, users: tuple[Session, Session], admin: Session
) -> None:
    alice, bob = users
    direct = await open_direct(api, alice, bob)
    await send_for_read(api, alice, direct)
    ticket = (await api.post("sessions/ws-tickets", headers=auth(bob))).json()["ticket"]
    async with web_socket(app, ticket) as legacy, online(app, api, admin) as outsider:
        assert (await event(legacy))["type"] == "ready"
        async with online(app, api, alice):
            another = await send_for_read(api, alice, direct)
            assert (await event(legacy))["last_event_seq"] == another
        assert (await api.put("blocks/" + account(bob), headers=auth(alice))).is_success
        assert (await event(legacy))["type"] == "user.changed"
        async with online(app, api, bob) as blocked:
            async with online(app, api, alice):
                assert await items(api, bob, "presence") == []
            assert (await api.delete("blocks/" + account(bob), headers=auth(alice))).is_success
            assert (await event(blocked))["type"] == "user.changed"
        await open_direct(api, admin, bob)
        assert (await event(outsider))["type"] == "user.changed"


async def test_revocation_removes_presence_for_the_expired_session(
    app: FastAPI, api: AsyncClient, users: tuple[Session, Session]
) -> None:
    alice, bob = users
    chat = await open_direct(api, alice, bob)
    await send_for_read(api, alice, chat)
    async with online(app, api, bob) as peer, online(app, api, alice) as outgoing:
        assert await event(peer) == HINT
        assert (await api.delete("sessions/" + alice["session_id"], headers=auth(alice))).is_success
        assert (await outgoing.get())["code"] == 1008
        assert await event(peer) == HINT
        [state] = await items(api, bob, "presence")
        assert state["online"] is False
        assert (await api.get("presence", headers=auth(alice))).status_code == 401


async def test_transport_loss_keeps_the_last_confirmed_visit(
    app: FastAPI, api: AsyncClient, users: tuple[Session, Session], realtime_engine: AsyncEngine
) -> None:
    alice, bob = users
    chat = await open_direct(api, alice, bob)
    await send_for_read(api, alice, chat)
    # Existing messages and login timestamps are not evidence of a visit.
    assert await items(api, bob, "presence") == []
    frames = asyncio.Queue()
    async with online(app, api, alice, frames=frames):
        async with realtime_engine.connect() as conn:
            pulse = await conn.scalar(text("SELECT last_seen_at FROM account_presence"))
        await frames.put({"type": "websocket.disconnect", "code": 1006})
    [offline] = await items(api, bob, "presence")
    assert not offline["online"] and datetime.fromisoformat(offline["last_seen_at"]) == pulse


async def test_concurrent_tab_opens_and_closes_emit_just_two_transitions(
    app: FastAPI,
    api: AsyncClient,
    users: tuple[Session, Session],
) -> None:
    alice, bob = users
    chat = await open_direct(api, alice, bob)
    await send_for_read(api, alice, chat)
    actor = UUID(account(alice))
    connections = [uuid4() for _ in range(6)]
    leases = RemotePresence()

    async def toggle(identifier: UUID, opening: bool) -> None:
        if opening:
            assert await leases.connect(actor, identifier)
        else:
            await leases.disconnect(identifier, lost=False)

    async with online(app, api, bob) as peer:
        for opening in (True, False):
            await asyncio.gather(*(toggle(identifier, opening) for identifier in connections))
            assert await event(peer) == HINT
            [state] = await items(api, bob, "presence")
            assert state["online"] is opening
            last = await send_for_read(api, alice, chat)
            assert (await event(peer))["last_event_seq"] == last


async def test_renewal_across_batches_skips_expired_and_unknown_connections(
    users: tuple[Session, Session], app
) -> None:
    actor = UUID(account(users[0]))
    stale, missing = uuid4(), uuid4()
    leases = RemotePresence()
    assert await leases.connect(actor, stale)
    # Seed the existing Redis wire format in one round trip. Exercise both
    # Realtime's batch boundary and Go's handling of stale socket owners.
    active = {uuid4() for _ in range(501)}
    now = datetime.now(UTC).timestamp()
    async with app.redis.pipeline() as pipe:
        pipe.zadd(
            app.prefix + "account:" + str(actor),
            {str(stale): 0, **{str(sid): now for sid in active}},
        )
        for sid in active:
            pipe.set(app.prefix + "socket:" + str(sid), str(actor), ex=30)
        await pipe.execute()
    renewals = presence.Renewals(leases)
    batches = {renewals.submit(sid) for sid in active | {stale, missing}}
    assert len(batches) == 2
    assert set.union(*await asyncio.gather(*batches)) == active


async def test_crashed_worker_expires_at_last_pulse_even_before_cleanup(
    api: AsyncClient, users: tuple[Session, Session], app
) -> None:
    alice, bob = users
    direct = await open_direct(api, alice, bob)
    await send_for_read(api, alice, direct)
    identifier = uuid4()
    service = RemotePresence()
    assert await service.connect(UUID(account(alice)), identifier)
    assert await service.renew({identifier, uuid4()}) == {identifier}
    [state] = await items(api, bob, "presence")
    assert state["online"]

    # Age both scores without evicting the socket key or changing the visit.
    async with app.redis.pipeline() as pipe:
        pipe.zadd(app.prefix + "account:" + account(alice), {str(identifier): 0})
        pipe.zadd(app.prefix + "index", {account(alice): 0})
        await pipe.execute()
    [expired] = await items(api, bob, "presence")
    assert not expired["online"]
    last = datetime.fromisoformat(expired["last_seen_at"])
    assert last <= datetime.now(UTC)
    assert not await service.renew({identifier})
    await service.disconnect(identifier, lost=False)
    [state] = await items(api, bob, "presence")
    assert datetime.fromisoformat(state["last_seen_at"]) == last


async def test_missing_pong_closes_socket_without_extending_device_activity(
    app: FastAPI,
    api: AsyncClient,
    users: tuple[Session, Session],
    identity_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alice, bob = users
    direct = await open_direct(api, alice, bob)
    await send_for_read(api, alice, direct)
    now = 0.0
    monkeypatch.setattr(presence, "monotonic", lambda: now)
    updated = datetime.now(UTC) - timedelta(minutes=5)
    async with identity_engine.begin() as conn:
        await conn.execute(
            text("UPDATE sessions SET last_user_activity_at=:at WHERE id=:sid"),
            {"at": updated, "sid": UUID(alice["session_id"])},
        )
    async with online(app, api, alice) as events:
        now = presence.PING_INTERVAL
        assert await event(events) == {"v": 1, "type": "ping"}
        now += presence.PING_INTERVAL
        assert (await events.get())["code"] == 1013
    headers = auth(alice) | {"X-User-Activity": "1"}
    assert (await api.get("presence", headers=headers)).is_success
    assert (await items(api, bob, "presence"))[0]["online"] is False
    async with identity_engine.connect() as conn:
        assert (
            await conn.scalar(
                text("SELECT last_user_activity_at FROM sessions WHERE id=:sid"),
                {"sid": UUID(alice["session_id"])},
            )
            == updated
        )


async def test_heartbeat_cannot_be_forged_or_used_to_select_an_account(
    app: FastAPI, api: AsyncClient, users: tuple[Session, Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    alice, bob = users
    now = 0.0
    monkeypatch.setattr(presence, "monotonic", lambda: now)
    frames = asyncio.Queue()
    async with online(app, api, alice, frames=frames) as events:
        now += presence.PING_INTERVAL
        assert (await event(events))["type"] == "ping"
        pong = {"v": 1, "type": "pong"}
        await frames.put({"type": "websocket.receive", "text": json.dumps(pong)})
        await open_direct(api, alice, bob)
        assert (await event(events))["type"] == "user.changed"
        now += presence.PING_INTERVAL
        assert (await event(events))["type"] == "ping"
        await frames.put(
            {"type": "websocket.receive", "text": json.dumps({**pong, "account_id": account(bob)})}
        )
        assert (await events.get())["code"] == 1008
    async with web_socket(app, "invalid", presence=True) as invalid:
        assert (await invalid.get())["code"] == 1008


async def test_presence_outage_keeps_delivery_and_recovers_only_after_a_live_pong(
    app: FastAPI, api: AsyncClient, users: tuple[Session, Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    from starlette.responses import Response

    alice, bob = users
    chat = await open_direct(api, alice, bob)
    await send_for_read(api, alice, chat)
    now = 0.0
    monkeypatch.setattr(presence, "monotonic", lambda: now)
    frames = asyncio.Queue()
    second = create_app(app.cluster.config("realtime"))
    service = app.apps["presence"]
    recovered = asyncio.Event()

    async def unavailable(scope, receive, send):
        await Response(status_code=503)(scope, receive, send)

    async def restored(scope, receive, send):
        await service(scope, receive, send)
        if scope["path"] == "/internal/presence/connect":
            recovered.set()

    with monkeypatch.context() as outage:
        async with second.router.lifespan_context(second):
            outage.setitem(app.apps, "presence", unavailable)
            async with online(app, api, alice):
                assert (await api.get("presence", headers=auth(alice))).status_code == 503
            async with online(second, api, bob, frames=frames) as events:
                now += presence.PING_INTERVAL
                seq = await send_for_read(api, alice, chat)
                assert (await event(events))["last_event_seq"] == seq
                assert await event(events) == {"v": 1, "type": "ping"}

                outage.setitem(app.apps, "presence", restored)
                assert await items(api, alice, "presence") == []
                await frames.put({"type": "websocket.receive", "text": '{"v":1,"type":"pong"}'})
                seq = await send_for_read(api, alice, chat)
                assert (await event(events))["last_event_seq"] == seq
                await asyncio.wait_for(recovered.wait(), 4)
                states = await items(api, alice, "presence")
                assert states == [
                    {"chat_id": chat["chat_id"], "online": True, "last_seen_at": None}
                ]
                # Alice's closed socket must never be replayed after recovery.
                assert await items(api, bob, "presence") == []
                outage.setitem(app.apps, "presence", unavailable)
                assert (
                    await api.delete("sessions/" + bob["session_id"], headers=auth(bob))
                ).is_success
                assert (await events.get())["code"] == 1008

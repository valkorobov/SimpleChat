"""Call lifecycle via actual service routes, Redis, Postgres and ASGI WebSockets."""

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from pydantic import TypeAdapter
from redis.exceptions import RedisError
from sqlalchemy import text

from simplechat.bootstrap.calls import Calls, router
from simplechat.calls.api import signaling
from simplechat.calls.domain import Endpoint, Room
from simplechat.calls.infrastructure.config import CallConfig
from simplechat.calls.infrastructure.redis import CallStore
from simplechat.shared import telemetry
from simplechat.shared.errors import AppError
from tests.integration import test_api, test_voip
from tests.integration.test_api import auth, open_direct, send_for_read
from tests.integration.test_groups import group, join
from tests.socket_client import web_socket

api = test_api.api
admin = test_api.admin
users = test_api.users
pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def calls(monkeypatch):
    monkeypatch.setenv("SIMPLECHAT_CALLS", "1")
    monkeypatch.setenv("SIMPLECHAT_VIDEO_CALLS", "1")
    monkeypatch.setenv("SIMPLECHAT_CALL_MEDIA_V2", "1")
    monkeypatch.delenv("SIMPLECHAT_CALLS_ACCOUNTS", raising=False)
    monkeypatch.delenv("SIMPLECHAT_VIDEO_CALLS_ACCOUNTS", raising=False)
    monkeypatch.delenv("SIMPLECHAT_TURN_RELAY_ONLY", raising=False)
    monkeypatch.setenv("SIMPLECHAT_TURN_SECRET", "a" * 32)
    monkeypatch.setenv(
        "SIMPLECHAT_TURN_URLS", "stun:example.org:3478,turn:example.org:3478?transport=udp"
    )


def command(endpoint):
    return {"request_id": str(uuid4()), "endpoint_id": endpoint}


def dial(chat, endpoint):
    return {**command(endpoint), "chat_id": chat["chat_id"], "membership_id": chat["membership_id"]}


VIDEO = {"X-Call-Video": "1"}
ANSWER_VIDEO = {**VIDEO, "X-Call-Answer": "video"}


async def place(api, users, endpoint, video=False):
    a, b = users
    chat = await open_direct(api, a, b)
    await send_for_read(api, a, chat)
    data = dial(chat, endpoint)
    res = await api.post("calls", headers=auth(a) | (VIDEO if video else {}), json=data)
    assert res.status_code == 200, res.text
    return res.json()["call"]["call_id"]


@pytest.mark.parametrize(
    "headers,answer,enabled",
    [({}, "audio", False), (VIDEO, "audio", True), (ANSWER_VIDEO, "video", True)],
)
async def test_invitation_and_first_answer_select_media(app, api, users, headers, answer, enabled):
    a, b = users
    alice, bob = str(uuid4()), str(uuid4())
    chat = await open_direct(api, a, b)
    await send_for_read(api, a, chat)
    data = dial(chat, alice) | {"requested_media": "video"}
    # A legacy/offline endpoint cannot request video by changing the body alone.
    assert (await api.post("calls", headers=auth(a), json=data)).status_code == 403
    first = (await api.post("calls", headers=auth(a) | VIDEO, json=data)).raise_for_status().json()
    assert first["call"]["requested_media"] == "video"
    assert (await api.post("calls", headers=auth(a) | VIDEO, json=data)).json() == first
    replay = data | {"requested_media": "audio"}
    assert (await api.post("calls", headers=auth(a) | VIDEO, json=replay)).status_code == 409
    path = "calls/" + first["call"]["call_id"]
    incoming = (await api.get(path, headers=auth(b))).raise_for_status().json()
    assert incoming["call"]["requested_media"] == "video"
    for mode in (headers, ANSWER_VIDEO, {}):
        response = await api.post(path + "/accept", headers=auth(b) | mode, json=command(bob))
        assert response.raise_for_status().json()["call"]["answered_media"] == answer
    other = await api.post(
        path + "/accept", headers=auth(b) | ANSWER_VIDEO, json=command(str(uuid4()))
    )
    assert other.status_code == 409
    for user, endpoint in ((a, alice), (b, bob)):
        ticket = await api.post(
            path + "/ticket", headers=auth(user), json={"endpoint_id": endpoint}
        )
        assert ticket.raise_for_status().json()["video_enabled"] is enabled
    owner, replica = replicas(app)
    room = await owner.current(UUID(a["profile"]["account_id"]))
    assert await replica.get(room.id) == room
    assert room.video_enabled is enabled and room.answered_media == answer


async def test_video_rollback_preserves_accepted_calls(api, users, monkeypatch):
    a, b = users
    alice, bob = str(uuid4()), str(uuid4())
    chat = await open_direct(api, a, b)
    await send_for_read(api, a, chat)

    async def invite(mode):
        return await api.post(
            "calls", headers=auth(a) | VIDEO, json=dial(chat, alice) | {"requested_media": mode}
        )

    async def answer(response):
        path = "calls/" + response.raise_for_status().json()["call"]["call_id"]
        result = await api.post(path + "/accept", headers=auth(b) | ANSWER_VIDEO, json=command(bob))
        assert result.is_success
        return path

    async def ticket(path):
        response = await api.post(path + "/ticket", headers=auth(a), json={"endpoint_id": alice})
        return response.raise_for_status().json()["video_enabled"]

    active = await answer(await invite("video"))
    assert await ticket(active)
    monkeypatch.setattr(CallConfig, "supports_video", lambda self, uid: False)
    assert await ticket(active)
    assert (await api.post(active + "/end", headers=auth(b), json=command(bob))).is_success
    assert (await invite("video")).status_code == 403
    voice = await answer(await invite("audio"))
    assert not await ticket(voice)


async def test_audio_signaling_rejects_video_control(app, api, users):
    a, b = users
    alice, bob = str(uuid4()), str(uuid4())
    cid = await place(api, users, alice)
    path = "calls/" + cid
    assert (await api.post(path + "/accept", headers=auth(b), json=command(bob))).is_success

    async def ticket(user, endpoint):
        response = await api.post(
            path + "/ticket", headers=auth(user), json={"endpoint_id": endpoint}
        )
        return response.raise_for_status().json()["ticket"]

    channel = "/v1/calls/signal"
    frames = asyncio.Queue()
    async with web_socket(
        app, await ticket(a, alice), path=channel, frames=frames, media_v2=True
    ) as x:
        assert await receive(x) == {"type": "ready"}
        async with web_socket(app, await ticket(b, bob), path=channel, media_v2=True) as y:
            assert await receive(y) == {"type": "ready"}
            assert await receive(x) == await receive(y) == {"type": "start", "generation": 1}
            control = {"type": "media", "camera": "off", "receive": False, "generation": 1}
            await frames.put({"type": "websocket.receive", "text": json.dumps(control)})
            assert (await asyncio.wait_for(x.get(), 2))["code"] == 1008


async def test_direct_and_blocks(api, users, admin):
    a, b = users
    chat = await open_direct(api, a, b)
    endpoint = str(uuid4())
    data = dial(chat, endpoint)
    assert (await api.post("calls", headers=auth(a), json=data)).status_code == 403
    await send_for_read(api, a, chat)
    assert (await api.post("calls", headers=auth(admin), json=data)).status_code == 403
    assert (
        await api.post("calls", headers=auth(a), json=data | {"membership_id": str(uuid4())})
    ).status_code == 403
    result = (await api.post("calls", headers=auth(a), json=data)).raise_for_status().json()
    assert result["call"]["state"] == "ringing" and result["call"]["selected"]
    assert (await api.post("calls", headers=auth(a), json=data)).json() == result
    path = "calls/" + result["call"]["call_id"]
    assert (await api.get(path, headers=auth(admin))).json()["call"] is None
    assert (
        await api.post(path + "/accept", headers=auth(admin), json=command(endpoint))
    ).status_code == 409
    assert (
        await api.post(path + "/ticket", headers=auth(a), json={"endpoint_id": endpoint})
    ).status_code == 409
    assert (await api.put("blocks/" + a["profile"]["account_id"], headers=auth(b))).is_success
    assert (
        await api.post(path + "/accept", headers=auth(b), json=command(endpoint))
    ).status_code == 403
    assert (await api.get("calls/current", headers=auth(a))).json()["call"] is None
    assert (await api.post("calls", headers=auth(a), json=dial(chat, endpoint))).status_code == 403


async def test_group_and_saved_messages_cannot_be_called(api, users, monkeypatch):
    monkeypatch.setenv("SIMPLECHAT_SAVED_MESSAGES", "1")
    a, b = users
    pair = await group(api, a)
    await join(api, a, pair, b)
    saved = (await api.post("chats/saved", headers=auth(a))).raise_for_status().json()
    for chat in (pair, saved):
        await send_for_read(api, a, chat)
        result = await api.post("calls", headers=auth(a), json=dial(chat, str(uuid4())))
        assert result.status_code == 403 and result.json()["code"] == "call_unavailable"


async def test_two_tabs_racing_and_no_replay(api, users):
    a, b = users
    alice, one, two = [str(uuid4()) for _ in range(3)]
    chat = await open_direct(api, a, b)
    await send_for_read(api, a, chat)
    data = dial(chat, alice)
    cid = (
        (await api.post("calls", headers=auth(a), json=data))
        .raise_for_status()
        .json()["call"]["call_id"]
    )
    path = "calls/" + cid
    reverse = await open_direct(api, b, a)
    assert (await api.post("calls", headers=auth(b), json=dial(reverse, one))).json()[
        "code"
    ] == "call_busy"
    responses = await asyncio.gather(
        *(api.post(path + "/accept", headers=auth(b), json=command(e)) for e in [one, two])
    )
    assert sorted(r.status_code for r in responses) == [200, 409]
    winner, loser = (one, two) if responses[0].is_success else (two, one)
    assert (await api.get("calls/current", headers=auth(b) | {"x-call-endpoint": loser})).json()[
        "call"
    ] is None
    assert (await api.post(path + "/end", headers=auth(b), json=command(loser))).status_code == 403
    assert (
        await api.post(path + "/decline", headers=auth(b), json=command(loser))
    ).status_code == 409
    assert (
        await api.post(path + "/ticket", headers=auth(b), json={"endpoint_id": loser})
    ).status_code == 409
    end = command(winner)
    for _ in range(2):
        assert (await api.post(path + "/end", headers=auth(b), json=end)).json()["call"] is None
    assert (await api.post("calls", headers=auth(a), json=data)).status_code == 409
    assert (await api.get("calls/current", headers=auth(b))).json()["call"] is None
    assert (await api.post("calls", headers=auth(b), json=dial(reverse, one))).is_success


async def test_limited_credential_after_access_expiry(api, users, identity_engine):
    alice, bob = [str(uuid4()) for _ in range(2)]
    a, b = users
    await test_voip.bind(api, b, None)
    cid = await place(api, users, alice)
    path = "calls/" + cid
    headers = {
        "authorization": f"Call {b['session_id']}:{test_voip.SECRET}",
        "x-call-endpoint": bob,
    }
    async with identity_engine.begin() as db:
        await db.execute(
            text("UPDATE sessions SET access_expires_at=now() WHERE id=:sid"),
            {"sid": b["session_id"]},
        )
    for other in ["calls/current", "chats", "sessions/current"]:
        assert (await api.get(other, headers=headers)).status_code >= 400
    assert (await api.get(path, headers=headers)).json()["call"]["peer_name"] == "SimpleChat"
    assert (await api.post(path + "/accept", headers=headers, json=command(bob))).is_success
    assert (await api.post(path + "/ticket", headers=headers, json={"endpoint_id": bob})).is_success
    async with identity_engine.begin() as db:
        await db.execute(
            text("UPDATE sessions SET revoked_at=now() WHERE id=:sid"), {"sid": b["session_id"]}
        )
    assert (await api.get(path, headers=headers)).status_code == 403
    assert (await api.get("calls/current", headers=auth(a) | {"x-call-endpoint": alice})).json()[
        "call"
    ] is None


async def receive(queue):
    raw = await asyncio.wait_for(queue.get(), 2)
    assert raw["type"] == "websocket.send", raw
    return json.loads(raw["text"])


def replicas(app):
    owner = app.apps["calls"].state.calls.store
    return owner, CallStore(app.redis, owner.channel)


async def test_recover_after_second_publish_fails(app, api, users, monkeypatch):
    a, b = users
    chat = await open_direct(api, a, b)
    await send_for_read(api, a, chat)
    data = dial(chat, str(uuid4()))
    owner, replica = replicas(app)
    publish = owner.redis.publish
    attempts = []

    async def fail_second(channel, message):
        if channel == owner.channel and message.startswith("call:"):
            attempts.append(message.split("|", 1)[0])
            if len(attempts) == 2:
                raise RedisError("recipient notification lost")
        return await publish(channel, message)

    monkeypatch.setattr(owner.redis, "publish", fail_second)
    failed = await api.post("calls", headers=auth(a), json=data)
    assert failed.status_code == 503 and failed.json()["code"] == "realtime_unavailable"

    # Lua committed both reservations before the recipient missed the hint.
    room = await replica.current(UUID(b["profile"]["account_id"]))
    assert room is not None
    incoming = (await api.get("calls/current", headers=auth(b))).raise_for_status().json()["call"]
    assert incoming["direction"] == "incoming" and incoming["state"] == "ringing"
    assert incoming["call_id"] == str(room.id)
    replay = (await api.post("calls", headers=auth(a), json=data)).raise_for_status().json()
    assert replay["call"]["call_id"] == str(room.id) and replay["call"]["selected"]
    assert attempts == [f"call:{user['profile']['account_id']}" for user in users]

    keys = replica.keys(room)[:3]
    for key in keys:
        assert 0 < await replica.redis.ttl(key) <= 30
        await replica.redis.pexpire(key, 1)
    await asyncio.sleep(0.01)
    assert await replica.redis.exists(*keys) == 0
    assert (await api.get("calls/current", headers=auth(b))).json()["call"] is None
    expired = await api.post("calls", headers=auth(a), json=data)
    assert expired.status_code == 409 and expired.json()["code"] == "call_gone"
    fresh = await api.post("calls", headers=auth(a), json=dial(chat, data["endpoint_id"]))
    assert fresh.raise_for_status().json()["call"]["call_id"] != str(room.id)


async def test_drain_closes_invitations_and_excludes_new_calls_across_replicas(app, api, users):
    alice, bob = str(uuid4()), str(uuid4())
    cid = await place(api, users, alice)
    owner, other = replicas(app)
    ringing = await owner.get(UUID(cid))
    assert ringing == await other.current(ringing.recipient)
    await other.redis.set(other.drain_key, "1")
    # Even a replica that already checked access cannot commit a late answer.
    with pytest.raises(AppError, match="call_gone"):
        await owner.accept(ringing, Endpoint.bind(ringing.recipient, uuid4(), False, UUID(bob)))
    assert (await api.get("calls/current", headers=auth(users[1]))).json()["call"] is None
    assert await owner.get(ringing.id) is None
    with pytest.raises(AppError, match="call_unavailable"):
        await owner.create(
            ringing.caller, ringing.recipient, ringing.chat, ringing.membership, uuid4()
        )


async def test_exhausted_signal_pool_does_not_block_health_or_commands(app, monkeypatch):
    runtime = app.apps["calls"].state.calls
    store = runtime.store
    monkeypatch.setattr(runtime.subscriptions.connection_pool, "max_connections", 1)
    caller = Endpoint.bind(uuid4(), uuid4(), True, uuid4())
    room, _ = await store.create(caller, uuid4(), uuid4(), uuid4(), uuid4())
    async with store.listen(room):
        with pytest.raises(RedisError):
            async with store.listen(room):
                pytest.fail("A second subscriber exceeded the connection limit")
        assert (await runtime.health()).audio
        assert await store.current(caller.account) == room
    # Disconnect releases the only slot, including on an aborted subscription.
    async with store.listen(room):
        assert await store.current(caller.account) == room


async def test_simultaneous_dials_and_expired_invitation(app):
    first, second = replicas(app)
    left, right = [Endpoint.bind(uuid4(), uuid4(), True, uuid4()) for _ in range(2)]
    chat_id = uuid4()
    outcomes = await asyncio.gather(
        first.create(left, right.account, chat_id, uuid4(), uuid4()),
        second.create(right, left.account, chat_id, uuid4(), uuid4()),
        return_exceptions=True,
    )
    assert (
        sum(isinstance(outcome, AppError) and outcome.code == "call_busy" for outcome in outcomes)
        == 1
    )
    ringing = await first.current(left.account)
    assert ringing is not None and ringing == await second.current(right.account)
    for key in second.keys(ringing)[:3]:
        assert 0 < await second.redis.ttl(key) <= 30
        await second.redis.pexpire(key, 1)
    await asyncio.sleep(0.01)
    with pytest.raises(AppError, match="call_gone"):
        await first.accept(ringing, right if ringing.recipient == right.account else left)
    assert await first.current(left.account) is None
    assert (await first.create(left, right.account, chat_id, uuid4(), uuid4()))[1]


async def test_rejoining_both_endpoints_renews_a_nearly_expired_lease(app):
    a, b = replicas(app)
    left, right = [Endpoint.bind(uuid4(), uuid4(), True, uuid4()) for _ in range(2)]
    ringing, _ = await a.create(left, right.account, uuid4(), uuid4(), uuid4())
    key = a.keys(ringing)[0]
    legacy = {
        "id",
        "chat",
        "membership",
        "caller",
        "recipient",
        "callee",
        "expires_at",
        "started",
        "accepted",
    }
    assert await a.redis.get(key) == TypeAdapter(Room).dump_json(ringing, include=legacy).decode()
    # An upgraded replica must accept and renew an existing audio reservation
    # without changing its layout or negotiating video with an older client.
    room = await b.accept(await b.get(ringing.id), right, callee_video=True, answer_video=True)
    assert not room.video_enabled and room.answered_media == "audio"
    assert await b.redis.get(key) == TypeAdapter(Room).dump_json(room, include=legacy).decode()
    assert await a.signal(room, "caller", "one", "join") == 0
    assert await b.signal(room, "callee", "two", "join") == 1
    await a.signal(room, "caller", "one", "leave")
    await b.signal(room, "callee", "two", "leave")
    for key in a.keys(room):
        await a.redis.expire(key, 3)
    await b.signal(room, "caller", "three", "join")
    assert await a.redis.ttl(a.keys(room)[0]) <= 3
    assert await a.signal(room, "callee", "four", "join") == 2
    for key in a.keys(room):
        assert await b.redis.ttl(key) > 15
    assert await b.signal(room, "callee", "two", "leave") == -2


@pytest.mark.parametrize("video", [False, True])
async def test_real_signaling_and_restart(app, api, users, monkeypatch, video):
    monkeypatch.setattr(signaling, "PING_INTERVAL", 1)
    a, b = users
    alice, bob = [str(uuid4()) for _ in range(2)]
    cid = await place(api, users, alice, video=video)
    path = "calls/" + cid
    result = await api.post(path + "/accept", headers=auth(b) | ANSWER_VIDEO, json=command(bob))
    assert result.is_success, result.text
    assert result.json()["call"]["answered_media"] == "audio"
    measured = []
    monkeypatch.setattr(
        telemetry.metrics.video_frame, "record", lambda *args: measured.append(args)
    )
    transitions = []
    monkeypatch.setattr(
        telemetry.metrics.camera_changes, "add", lambda count, labels: transitions.append(labels)
    )
    owner, other = replicas(app)
    await other.redis.set(other.drain_key, "1")

    async def ticket(user, ep):
        body = (
            (await api.post(path + "/ticket", headers=auth(user), json={"endpoint_id": ep}))
            .raise_for_status()
            .json()
        )
        assert "username" not in body["ice_servers"][0]
        assert body["ice_servers"][1]["credential"]
        assert body["video_enabled"] is video
        return body["ticket"]

    sa, sb = await ticket(a, alice), await ticket(b, bob)
    channel = "/v1/calls/signal"
    left, right = asyncio.Queue(), asyncio.Queue()
    async with web_socket(app, sa, path=channel, frames=left) as x:
        assert await receive(x) == {"type": "ready"}
        async with web_socket(app, sa, path=channel) as replay:
            assert (await replay.get())["code"] == 1008
        async with web_socket(app, sb, path=channel, frames=right) as y:
            assert await receive(y) == {"type": "ready"}
            assert await receive(x) == await receive(y) == {"type": "start", "generation": 1}
            for sender, receiver, frame in [
                (left, y, {"type": "offer", "sdp": "test-offer"}),
                (right, x, {"type": "answer", "sdp": "test-answer"}),
                (
                    left,
                    y,
                    {"type": "ice", "candidate": "test-ice", "sdpMid": "0", "sdpMLineIndex": 0},
                ),
            ]:
                frame["generation"] = 1
                await sender.put({"type": "websocket.receive", "text": json.dumps(frame)})
                assert await receive(receiver) == frame
            media = {
                "type": "media",
                "generation": 1,
                "camera": "requested",
                "request_id": str(uuid4()).upper(),
                "reply_to": None,
                "receive": False,
            }
            if video:
                # The callee can send the first video without generating an SDP offer.
                await right.put({"type": "websocket.receive", "text": json.dumps(media)})
                assert await receive(x) == media
                approved = media | {
                    "reply_to": media["request_id"],
                    "request_id": None,
                    "receive": True,
                    "camera": "off",
                }
                await left.put({"type": "websocket.receive", "text": json.dumps(approved)})
                assert await receive(y) == approved
                sending = media | {"camera": "on"}
                await right.put({"type": "websocket.receive", "text": json.dumps(sending)})
                assert await receive(x) == sending
                for _ in range(2):
                    await left.put(
                        {
                            "type": "websocket.receive",
                            "text": '{"type":"video_frame","generation":1,"elapsed_ms":250}',
                        }
                    )
                await left.put({"type": "websocket.receive", "text": json.dumps(approved)})
                assert await receive(y) == approved  # Diagnostics are local to Realtime.
                assert measured == [(0.25, {"side": "caller"})]
                assert transitions == [
                    {"previous": "off", "state": "requested", "side": "callee"},
                    {"previous": "requested", "state": "on", "side": "callee"},
                ]
                assert await owner.get(UUID(cid)) == await other.get(UUID(cid))
            await right.put(
                {"type": "websocket.receive", "text": '{"type":"restart","generation":1}'}
            )
            assert await receive(x) == await receive(y) == {"type": "start", "generation": 2}
            if video:
                await right.put({"type": "websocket.receive", "text": json.dumps(media)})
                current = media | {"generation": 2, "request_id": str(uuid4())}
                await right.put({"type": "websocket.receive", "text": json.dumps(current)})
                assert await receive(x) == current
            for sender, receiver in ((left, x), (right, y)):
                assert await receive(receiver) == {"type": "ping"}
                await sender.put({"type": "websocket.receive", "text": '{"type":"pong"}'})
            assert await owner.get(UUID(cid)) is not None
            await left.put(
                {"type": "websocket.receive", "text": '{"type":"offer","sdp":"old","generation":1}'}
            )
            assert (await api.post(path + "/end", headers=auth(a), json=command(alice))).is_success
            assert await receive(x) == await receive(y) == {"type": "ended"}


@pytest.fixture
async def media_peers(app, api, users):
    a, b = users
    alice, bob = str(uuid4()), str(uuid4())
    cid = await place(api, users, alice, video=True)
    path = "calls/" + cid
    response = await api.post(path + "/accept", headers=auth(b) | VIDEO, json=command(bob))
    assert response.is_success
    _, store = replicas(app)
    service = Calls(store, CallConfig.load())
    replica = FastAPI()
    replica.include_router(router(service, lambda: None, "https://chat.test"), prefix="/v1")

    @asynccontextmanager
    async def connect(caller, *, v2=True):
        user, endpoint, server = (a, alice, app) if caller else (b, bob, replica)
        ticket = await api.post(
            path + "/ticket", headers=auth(user), json={"endpoint_id": endpoint}
        )
        frames = asyncio.Queue()

        async def send(frame):
            payload = frame if isinstance(frame, str) else json.dumps(frame)
            await frames.put({"type": "websocket.receive", "text": payload})

        async with web_socket(
            server,
            ticket.raise_for_status().json()["ticket"],
            path="/v1/calls/signal",
            frames=frames,
            media_v2=v2,
        ) as messages:
            assert await receive(messages) == {"type": "ready"}
            yield send, messages

    return connect, service


def snapshot(generation):
    return {
        "type": "media_v2",
        "generation": generation,
        "source": "none",
        "state": "off",
        "request_id": None,
        "reply_to": None,
        "receive": False,
        "receive_limit": "360p",
    }


async def test_media_v2_consent_across_replicas(media_peers, monkeypatch):
    connect, _ = media_peers
    async with connect(True) as (left, x), connect(False) as (right, y):
        start = {"type": "start", "generation": 1, "media_version": 2}
        assert await receive(x) == await receive(y) == start
        off = snapshot(1)
        screen = off | {
            "source": "screen",
            "state": "requested",
            "request_id": str(uuid4()).upper(),
        }
        consent = off | {"reply_to": screen["request_id"], "receive": True}
        active = screen | {"state": "on"}
        await right(screen)
        assert await receive(x) == screen
        await right(active)  # No consent yet. SDP and ICE must still get through.
        ice = {
            "type": "ice",
            "candidate": "first",
            "generation": 1,
            "sdpMid": "0",
            "sdpMLineIndex": 0,
        }
        await right(ice)
        assert await receive(x) == ice
        await left(consent)
        assert await receive(y) == consent
        await right(active | {"source": "camera"})  # Cannot substitute a different source.
        await right(active)
        assert await receive(x) == active
        await left(consent | {"receive": False})
        assert await receive(y) == consent | {"receive": False}
        await right(active)
        await right(off)
        assert await receive(x) == off

        camera = screen | {"source": "camera", "request_id": str(uuid4())}
        await right(camera)
        assert await receive(x) == camera
        await left(consent)  # A late reply must not approve the current camera.
        assert await receive(y) == off
        await right(camera | {"state": "on"})
        await right(ice)
        assert await receive(x) == ice

        await left({"type": "restart", "generation": 1})
        assert await receive(x) == await receive(y) == start | {"generation": 2}
        await right(active)
        await right(active | {"generation": 2})
        await right(snapshot(2))
        assert await receive(x) == snapshot(2)
        monkeypatch.setattr(signaling, "CONSENT_TIMEOUT", 0.02)
        await right(screen | {"generation": 2})
        assert await receive(x) == screen | {"generation": 2}
        await asyncio.sleep(0.03)
        await left(consent | {"generation": 2})
        assert await receive(y) == snapshot(2)


async def test_media_v2_new_socket_and_rollback(media_peers):
    connect, service = media_peers
    legacy = {
        "type": "media",
        "camera": "off",
        "receive": False,
        "request_id": None,
        "reply_to": None,
    }
    start = {"type": "start", "generation": 1}
    async with connect(True) as (left, x):
        async with connect(False) as (_, y):
            assert await receive(x) == await receive(y) == start | {"media_version": 2}
            # A replacement socket from an old client cannot inherit v2.
            async with connect(False, v2=False) as (old, z):
                assert await receive(x) == await receive(z) == start | {"generation": 2}
                await left(legacy | {"generation": 2})
                assert await receive(z) == legacy | {"generation": 2}
                await old(snapshot(2))
                assert (await asyncio.wait_for(z.get(), 2))["code"] == 1008
        async with connect(False) as (right, y):
            assert (
                await receive(x)
                == await receive(y)
                == start | {"generation": 3, "media_version": 2}
            )
            service.config = replace(service.config, media_v2=False)
            await right(snapshot(3))
            assert await receive(x) == snapshot(3)
            await right({"type": "restart", "generation": 3})
            assert await receive(x) == await receive(y) == start | {"generation": 4}
            await right(legacy | {"generation": 4})
            assert await receive(x) == legacy | {"generation": 4}
            await left({"type": "restart", "generation": 4})
            assert await receive(x) == await receive(y) == start | {"generation": 5}
        async with connect(False) as (_, y):
            assert await receive(x) == await receive(y) == start | {"generation": 6}
            await left({"type": "offer", "sdp": "still connected", "generation": 6})
            assert (await receive(y))["sdp"] == "still connected"


async def test_peer_left_only_for_negotiated_generation_and_current_socket(media_peers):
    connect, _ = media_peers
    start = {"type": "start", "generation": 1, "media_version": 2}
    async with connect(True) as (left, x):
        async with connect(False) as (_, y):
            assert await receive(x) == await receive(y) == start
            async with connect(False) as (right, z):
                assert await receive(x) == await receive(z) == start | {"generation": 2}
                await right(snapshot(2))
                assert await receive(x) == snapshot(2)  # No leave for the replaced socket.
            assert await receive(x) == {"type": "peer_left", "generation": 2}
            await left(snapshot(2))  # Late data cannot enter a new generation.
        async with connect(False, v2=False) as (_, y):
            assert await receive(x) == await receive(y) == {"type": "start", "generation": 3}
        async with connect(False) as (_, y):
            assert await receive(x) == await receive(y) == start | {"generation": 4}


@pytest.mark.parametrize("violation", ["legacy", "bad_uuid", "too_large", "too_many"])
async def test_media_v2_rejects_wrong_protocol_and_limits(media_peers, violation):
    connect, _ = media_peers
    async with connect(True) as (left, x), connect(False) as (_, y):
        assert (
            await receive(x)
            == await receive(y)
            == {"type": "start", "generation": 1, "media_version": 2}
        )
        off = snapshot(1)
        if violation == "legacy":
            await left({"type": "media", "generation": 1, "camera": "off", "receive": False})
        elif violation == "bad_uuid":
            await left(off | {"reply_to": "not-a-uuid"})
        elif violation == "too_large":
            await left(json.dumps(off).ljust(1024))
            assert await receive(y) == off
            await left(json.dumps(off).ljust(1025))
        else:
            await left({"type": "video_frame", "generation": 1, "elapsed_ms": 100})
            for _ in range(39):
                await left(off)
                assert await receive(y) == off
            await left(off)
        assert (await asyncio.wait_for(x.get(), 2))["code"] == 1008

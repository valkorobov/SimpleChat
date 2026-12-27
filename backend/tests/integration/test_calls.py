"""Call lifecycle via actual service routes, Redis, Postgres and ASGI WebSockets."""

import asyncio
import json
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from simplechat.bootstrap.calls import CallConfig
from simplechat.shared import telemetry
from simplechat.shared.errors import AppError
from simplechat.sync.infrastructure import signaling
from simplechat.sync.infrastructure.calls import CallStore, Endpoint
from simplechat.sync.infrastructure.redis_runtime import RedisRuntime
from tests.integration import test_api, test_voip
from tests.integration.test_api import auth, open_direct, send_for_read
from tests.socket_client import web_socket

api = test_api.api
admin = test_api.admin
users = test_api.users
pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def calls(monkeypatch):
    monkeypatch.setenv("SIMPLECHAT_CALLS", "1")
    monkeypatch.setenv("SIMPLECHAT_VIDEO_CALLS", "1")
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
    async with web_socket(app, await ticket(a, alice), path=channel, frames=frames) as x:
        assert await receive(x) == {"type": "ready"}
        async with web_socket(app, await ticket(b, bob), path=channel) as y:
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
    service = app.apps["realtime"].state
    return (
        CallStore(service.redis, service.runtime),
        CallStore(app.redis, RedisRuntime(app.redis, service.runtime.channel)),
    )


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
    assert await a.redis.get(key) == ringing.model_dump_json(include=legacy)
    # An upgraded replica must accept and renew an existing audio reservation
    # without changing its layout or negotiating video with an older client.
    room = await b.accept(await b.get(ringing.id), right, callee_video=True, answer_video=True)
    assert not room.video_enabled and room.answered_media == "audio"
    assert await b.redis.get(key) == room.model_dump_json(include=legacy)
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

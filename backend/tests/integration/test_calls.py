"""Call lifecycle via actual service routes, Redis, Postgres and ASGI WebSockets."""

import asyncio
import json
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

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
    monkeypatch.delenv("SIMPLECHAT_CALLS_ACCOUNTS", raising=False)
    monkeypatch.delenv("SIMPLECHAT_TURN_RELAY_ONLY", raising=False)
    monkeypatch.setenv("SIMPLECHAT_TURN_SECRET", "a" * 32)
    monkeypatch.setenv(
        "SIMPLECHAT_TURN_URLS", "stun:example.org:3478,turn:example.org:3478?transport=udp"
    )


def command(endpoint):
    return {"request_id": str(uuid4()), "endpoint_id": endpoint}


def dial(chat, endpoint):
    return {**command(endpoint), "chat_id": chat["chat_id"], "membership_id": chat["membership_id"]}


async def place(api, users, endpoint):
    a, b = users
    chat = await open_direct(api, a, b)
    await send_for_read(api, a, chat)
    data = dial(chat, endpoint)
    res = await api.post("calls", headers=auth(a), json=data)
    assert res.status_code == 200, res.text
    return res.json()["call"]["call_id"]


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
    room = await b.accept(ringing, right)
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


async def test_real_signaling_and_restart(app, api, users, monkeypatch):
    monkeypatch.setattr(signaling, "PING_INTERVAL", 1)
    a, b = users
    alice, bob = [str(uuid4()) for _ in range(2)]
    cid = await place(api, users, alice)
    path = "calls/" + cid
    result = await api.post(path + "/accept", headers=auth(b), json=command(bob))
    assert result.is_success, result.text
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
            await right.put(
                {"type": "websocket.receive", "text": '{"type":"restart","generation":1}'}
            )
            assert await receive(x) == await receive(y) == {"type": "start", "generation": 2}
            for sender, receiver in ((left, x), (right, y)):
                assert await receive(receiver) == {"type": "ping"}
                await sender.put({"type": "websocket.receive", "text": '{"type":"pong"}'})
            assert await owner.get(UUID(cid)) is not None
            await left.put(
                {"type": "websocket.receive", "text": '{"type":"offer","sdp":"old","generation":1}'}
            )
            assert (await api.post(path + "/end", headers=auth(a), json=command(alice))).is_success
            assert await receive(x) == await receive(y) == {"type": "ended"}

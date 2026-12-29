"""Authenticated ActivityKit waiting requests with real Redis/Postgres, mocked APNs."""

import asyncio
import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from time import time
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select, update

from simplechat.bootstrap import notifications as push
from simplechat.bootstrap import transport
from simplechat.bootstrap.call_activities import CallActivities
from simplechat.bootstrap.group_calls import GroupCalls
from simplechat.notifications.infrastructure.persistence import CallActivity
from tests.integration import test_group_calls as groups
from tests.integration import test_notifications as notifications
from tests.integration.test_api import auth
from tests.integration.test_group_calls import P, call, create

pytestmark = pytest.mark.integration
api = groups.api
users = groups.users
admin = groups.admin
config = groups.config
provider = notifications.provider
database = notifications.database

TOKEN = "fb" * 32
VERSION = 1_779_100_000_123


@pytest.fixture(autouse=True)
def enabled(monkeypatch, request, provider):
    value = getattr(request, "param", "1")
    monkeypatch.setenv("SIMPLECHAT_CALL_ACTIVITIES", value)
    provider.sent = asyncio.Event()

    async def record(request):
        response = await provider.respond(request)
        provider.sent.set()
        return response

    provider.apns.transport = httpx.MockTransport(record)
    return value == "1"


@pytest.fixture
async def lobby(api, users):
    host, user = users
    room = (await api.post(P, headers=auth(host), json=create())).raise_for_status().json()
    uid = room["room"]["id"]
    (await call(api, "start", uid, auth(host), str(uuid4()))).raise_for_status()
    ep = str(uuid4())
    waiting = (
        (await call(api, "join", uid, auth(user), ep, code=room["code"])).raise_for_status().json()
    )["room"]
    assert waiting["status"] == "waiting"
    assert 115 < datetime.fromisoformat(waiting["admission_expires_at"]).timestamp() - time() <= 120
    return {
        "room_id": uid,
        "endpoint_id": ep,
        "seat_id": waiting["self_id"],
        "token": TOKEN,
        "version": VERSION,
    }


@pytest.fixture
def path():
    return "notifications/call-activities/" + str(uuid4())


async def decide(api, users, lobby, action="approve"):
    return (
        await call(
            api, action, lobby["room_id"], auth(users[0]), str(uuid4()), target=lobby["seat_id"]
        )
    ).raise_for_status()


async def sent(provider, n):
    async with asyncio.timeout(4):
        while len(provider.requests) < n:
            await provider.sent.wait()
            provider.sent.clear()
    request = provider.requests[n - 1]
    assert request.headers["apns-topic"] == "chat.example.push-type.liveactivity"
    assert request.headers["apns-push-type"] == "liveactivity"
    return json.loads(request.content)["aps"]


@pytest.mark.parametrize("enabled", ["0"], indirect=True)
async def test_opt_in(api, users, lobby, path, enabled):
    assert not (await api.get(P + "/config")).json()["call_activities"]
    assert (await api.put(path, headers=auth(users[1]), json=lobby)).status_code == 503


async def test_bound_token_approval_and_single_join(api, users, lobby, path, provider, database):
    host, user = users
    headers = auth(user)
    assert (await api.get(P + "/config")).json()["call_activities"]
    uid, ep, seat = lobby["room_id"], lobby["endpoint_id"], lobby["seat_id"]
    other = (await call(api, "snapshot", uid, headers, str(uuid4()))).json()["room"]
    assert other["admission_expires_at"] is None and other["self_id"] is None
    assert (await api.put(path, headers=auth(host), json=lobby)).status_code == 404
    for field in ("seat_id", "endpoint_id"):
        reply = await api.put(path, headers=headers, json=lobby | {field: str(uuid4())})
        assert reply.status_code == 404
    assert (await api.put(path, headers=headers, json=lobby)).status_code == 204
    async with database() as db:
        row = (await db.scalars(select(CallActivity))).one()
        assert bytes.fromhex(TOKEN) not in row.ciphertext and row.version == VERSION
    await api.delete(path, headers=auth(host))
    new_token = "aa" * 32
    rotated = lobby | {"version": VERSION + 1, "token": new_token}
    assert (await api.put(path, headers=headers, json=rotated)).status_code == 204
    assert (await api.put(path, headers=headers, json=lobby)).status_code == 409
    assert not provider.requests
    await decide(api, users, lobby)
    update = await sent(provider, 1)
    assert provider.requests[0].url.path == "/3/device/" + new_token
    state = (await call(api, "snapshot", uid, headers, ep)).json()["room"]
    deadline = int(datetime.fromisoformat(state["admission_expires_at"]).timestamp())
    assert 25 < deadline - time() <= 30
    assert update == {
        "event": "update",
        "timestamp": update["timestamp"],
        "stale-date": deadline,
        "content-state": {"status": "approved", "expiresAt": deadline},
        "alert": {"title": "SimpleChat", "body": "Вход в звонок разрешён"},
    }
    assert provider.requests[0].headers["apns-expiration"] == str(deadline)
    # Repeated registrations and delayed hints cannot send another approval.
    assert (await api.put(path, headers=headers, json=rotated)).status_code == 204
    wrong = await call(api, "join", uid, headers, ep, expected_approved_seat_id=str(uuid4()))
    assert wrong.status_code == 409
    request = {"expected_approved_seat_id": seat, "request_id": str(uuid4())}
    for _ in range(2):
        connected = (await call(api, "join", uid, headers, ep, **request)).raise_for_status().json()
        assert connected["rtc"] and connected["room"]["self_id"] == seat
    end = await sent(provider, 2)
    assert end["event"] == "end" and end["content-state"]["status"] == "ended"
    assert end["dismissal-date"] < end["timestamp"] and "alert" not in end
    async with database() as db:
        assert not await db.scalar(select(CallActivity))
    assert (await api.put(path, headers=headers, json=rotated)).status_code == 404


@pytest.mark.parametrize("enabled", ["0", "1"], indirect=True)
async def test_activity_request_cost(enabled, app, api, users, provider, monkeypatch):
    """Reproducible request counts. Drive the normal sweep by hand, independent of CPU speed."""
    host, user = map(auth, users)
    initial = (await api.post(P, headers=host, json=create())).raise_for_status().json()
    uid, code = initial["room"]["id"], initial["code"]
    origin = str(uuid4())
    (await call(api, "start", uid, host, origin)).raise_for_status()
    service = app.apps["calls"].state.calls.groups

    async def manual_refresh(*args):
        pass

    monkeypatch.setattr(GroupCalls, "refresh", manual_refresh)
    tasks = set()
    schedule = CallActivities.schedule

    def watch(sender, seats):
        schedule(sender, seats)
        tasks.update(sender.pending)

    monkeypatch.setattr(CallActivities, "schedule", watch)

    async def settle():
        await asyncio.gather(*service.activities)
        await asyncio.gather(*tasks)
        tasks.clear()

    counts = Counter()

    async def count(request):
        if request.url.path.startswith("/v1/"):
            counts["public"] += 1
        else:
            counts[request.url.path] += 1

    api.event_hooks["request"].append(count)
    transport._http.event_hooks["request"].append(count)
    for i in range(5):
        ep = str(uuid4())
        waiting = (await call(api, "join", uid, user, ep, code=code)).raise_for_status().json()
        seat = waiting["room"]["self_id"]
        path = "notifications/call-activities/" + str(uuid4())
        if enabled:
            body = dict(room_id=uid, endpoint_id=ep, seat_id=seat, version=1, token=uuid4().hex)
            (await api.put(path, headers=user, json=body)).raise_for_status()
            await settle()
        decision = dict(target=seat, request_id=str(uuid4()))
        # A retry after a lost response must not trigger another push.
        for _ in range(2):
            (await call(api, "approve", uid, host, origin, **decision)).raise_for_status()
        await settle()
        (await call(api, "join", uid, user, ep, expected_approved_seat_id=seat)).raise_for_status()
        await settle()
        if enabled:
            (await api.delete(path, headers=user)).raise_for_status()
        if i == 0:
            joined = counts.copy()
            counts.clear()
            before = len(provider.requests)
            for _ in range(10):
                await service.sweep(UUID(uid))
                for headers, endpoint in ((host, origin), (user, ep)):
                    (await call(api, "snapshot", uid, headers, endpoint)).raise_for_status()
            await settle()
            assert len(provider.requests) == before
            assert not any("activity-" in path for path in counts)
            print("stable", enabled, dict(counts))
            counts.clear()
            counts.update(joined)
        (await call(api, "leave", uid, user, ep)).raise_for_status()
        await settle()
    events = Counter(json.loads(r.content)["aps"]["event"] for r in provider.requests)
    assert events == ({"update": 5, "end": 5} if enabled else {})
    assert counts["/internal/calls/activity-changed"] == (10 if enabled else 0)
    print("admission", enabled, dict(counts), "APNs", dict(events))


async def test_expired_decision_cannot_reapply(api, users, app, lobby):
    uid, ep, seat = lobby["room_id"], lobby["endpoint_id"], lobby["seat_id"]
    headers = auth(users[1])
    reply = await call(api, "join", uid, headers, ep, expected_approved_seat_id=seat)
    assert reply.status_code == 409
    await decide(api, users, lobby)
    store = app.apps["calls"].state.calls.groups.store
    room, before = await store.get(UUID(uid))
    room.participant(UUID(seat)).expires = time() - 1
    assert await store.save(room, before)
    # Even a valid new link must not make an old tap a new application.
    code = (await call(api, "link", uid, auth(users[0]), str(uuid4()))).json()["code"]
    old = await call(api, "join", uid, headers, ep, expected_approved_seat_id=seat, code=code)
    assert old.status_code == 409
    state = (await call(api, "snapshot", uid, headers, ep, code=code)).json()["room"]
    assert state["self_id"] is None and state["status"] == "outside"


async def test_late_registration_and_old_410(api, users, lobby, path, provider, database):
    await decide(api, users, lobby)
    release = asyncio.Event()
    started = asyncio.Event()
    finished = asyncio.Event()

    async def replaced(request):
        provider.requests.append(request)
        provider.sent.set()
        if request.url.path.endswith(TOKEN):
            started.set()
            await release.wait()
            finished.set()
            return httpx.Response(410, json={"reason": "Unregistered"})
        return httpx.Response(200)

    provider.apns.transport = httpx.MockTransport(replaced)
    headers = auth(users[1])
    assert (await api.put(path, headers=headers, json=lobby)).status_code == 204
    await asyncio.wait_for(started.wait(), 4)
    rotated = lobby | {"version": VERSION + 1, "token": "42" * 32}
    assert (await api.put(path, headers=headers, json=rotated)).status_code == 204
    release.set()
    await asyncio.wait_for(finished.wait(), 4)
    repaired = await sent(provider, 2)
    assert repaired["event"] == "update" and "alert" not in repaired
    async with database() as db:
        assert await db.scalar(select(CallActivity.version)) == VERSION + 1
    assert (await api.delete(path, headers=headers)).status_code == 204
    async with database() as db:
        assert not await db.scalar(select(CallActivity))


async def test_expiry_sweep_ends_approved_activity(app, api, users, lobby, path, provider):
    headers = auth(users[1])
    assert (await api.put(path, headers=headers, json=lobby)).status_code == 204
    await decide(api, users, lobby)
    assert (await sent(provider, 1))["event"] == "update"
    groups = app.apps["calls"].state.calls.groups
    uid = UUID(lobby["room_id"])
    room, before = await groups.store.get(uid)
    room.participant(UUID(lobby["seat_id"])).expires = time() - 1
    assert await groups.store.save(room, before)
    await groups.sweep(uid)
    assert (await sent(provider, 2))["event"] == "end"


async def test_lost_push_and_expired_subscription(api, users, lobby, path, provider, database):
    headers = auth(users[1])
    assert (await api.put(path, headers=headers, json=lobby)).status_code == 204
    provider.status = 503
    await decide(api, users, lobby)
    assert (await sent(provider, 1))["event"] == "update"
    async with database.begin() as db:
        await db.execute(
            update(CallActivity).values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
    await push.prune(database)
    async with database() as db:
        assert not await db.scalar(select(CallActivity))
    result = await call(
        api,
        "join",
        lobby["room_id"],
        headers,
        lobby["endpoint_id"],
        expected_approved_seat_id=lobby["seat_id"],
    )
    assert result.raise_for_status().json()["rtc"]
    assert len(provider.requests) == 1


@pytest.mark.parametrize("event", ["reject", "revoke", "logout", "end"])
async def test_termination(api, users, lobby, path, provider, database, event):
    assert (await api.put(path, headers=auth(users[1]), json=lobby)).status_code == 204
    if event == "logout":
        user = users[1]
        (await api.delete("sessions/" + user["session_id"], headers=auth(user))).raise_for_status()
        assert not provider.requests
    else:
        await decide(api, users, lobby, event)
        aps = await sent(provider, 1)
        assert aps["event"] == "end" and "alert" not in aps
    async with database() as db:
        assert not await db.scalar(select(CallActivity))

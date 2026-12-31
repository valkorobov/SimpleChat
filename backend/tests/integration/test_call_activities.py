"""Authenticated ActivityKit waiting requests with real Redis/Postgres, Go Notifications and disabled APNs."""

from datetime import datetime
from time import time
from uuid import UUID, uuid4

import pytest

from simplechat.bootstrap import transport
from tests.integration import test_group_calls as groups
from tests.integration.test_api import auth
from tests.integration.test_group_calls import P, call, create

pytestmark = pytest.mark.integration
api = groups.api
users = groups.users
admin = groups.admin
config = groups.config

TOKEN = "fb" * 32
VERSION = 1_779_100_000_123


@pytest.fixture(autouse=True)
def enabled(monkeypatch, request):
    value = getattr(request, "param", "1")
    monkeypatch.setenv("SIMPLECHAT_CALL_ACTIVITIES", value)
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


@pytest.mark.parametrize("enabled", ["0"], indirect=True)
async def test_opt_in(api, users, lobby, path, enabled):
    assert not (await api.get(P + "/config")).json()["call_activities"]
    assert (await api.put(path, headers=auth(users[1]), json=lobby)).status_code == 503


async def test_admission_rpc_is_bound_to_the_waiting_device(api, users, lobby):
    host, user = users
    body = {key: lobby[key] for key in ("room_id", "endpoint_id", "seat_id")}
    body.update(account_id=user["profile"]["account_id"], session_id=user["session_id"])
    path = "/internal/calls/activity-verify"
    assert (await transport.post("calls", path, body))["status"] == "waiting"
    for field in ("seat_id", "endpoint_id", "session_id"):
        mismatch = body | {field: str(uuid4())}
        assert await transport.post("calls", path, mismatch) is None
    await decide(api, users, lobby)
    assert (await transport.post("calls", path, body))["status"] == "approved"
    uid, ep = lobby["room_id"], lobby["endpoint_id"]
    cmd = {"expected_approved_seat_id": lobby["seat_id"]}
    (await call(api, "join", uid, auth(user), ep, **cmd)).raise_for_status()
    assert await transport.post("calls", path, body) is None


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

"""Exercise multi-service access policy and real Redis races, substituting only the SFU."""

import asyncio
import json
import os
from time import time
from uuid import UUID, uuid4

import httpx
import jwt
import pytest

from simplechat.bootstrap import check_calls_drain
from simplechat.calls.infrastructure.livekit import LiveKit
from tests.integration import test_api, test_notifications, test_web_push_delivery
from tests.integration.test_api import auth
from tests.integration.test_calls import dial
from tests.integration.test_groups import group, join, membership
from tests.integration.web_push import ORDINARY, bind, browser
from tests.socket_client import web_socket

provider = test_notifications.provider
service = test_web_push_delivery.service
api = test_api.api
admin = test_api.admin
users = test_api.users
alice_other_device = test_api.alice_other_device
pytestmark = pytest.mark.integration

WEB = {"X-SimpleChat-Client": "web", "Origin": "https://chat.test", "X-CSRF-Protection": "1"}
P = "calls/rooms"


@pytest.fixture(autouse=True)
def config(monkeypatch):
    for name in (
        "GROUP_CALLS",
        "GROUP_VIDEO",
        "GROUP_GUESTS",
        "GROUP_SCREEN",
        "GROUP_EXTERNAL",
        "GROUP_INVITES",
        "CALLS",
    ):
        monkeypatch.setenv("SIMPLECHAT_" + name, "1")
    for name, value in {
        "LIVEKIT_KEY": "abc",
        "LIVEKIT_SECRET": "s" * 40,
        "SFU_SECRET": "g" * 40,
        "LIVEKIT_INTERNAL": "http://livekit",
        "LIVEKIT_URL": "wss://sfu.test",
        "SFU_GATEWAY": "http://gateway",
        "TURN_SECRET": "t" * 40,
        "TURN_URLS": "turn:example.org:3478?transport=udp",
    }.items():
        monkeypatch.setenv("SIMPLECHAT_" + name, value)

    async def ready(self):
        return True

    async def rpc(self, method, room, **values):
        return {}

    monkeypatch.setattr(LiveKit, "ready", ready)
    monkeypatch.setattr(LiveKit, "rpc", rpc)


def create(chat=None, access="accounts", approval=True):
    return {
        "access": access,
        "approval": approval,
        "request_id": str(uuid4()),
        **({"chat_id": chat["chat_id"], "membership_id": chat["membership_id"]} if chat else {}),
    }


async def call(api, action, uid, headers, ep, **kw):
    return await api.post(f"{P}/{uid}/{action}", headers=headers, json={"endpoint_id": ep, **kw})


async def test_room_event_is_opt_in_and_does_not_replace_chat_stream(app, api, users):
    a, b = users
    direct = await test_api.open_direct(api, a, b)

    async def ticket(user):
        response = await api.post("sessions/ws-tickets", headers=auth(user))
        return response.raise_for_status().json()["ticket"]

    async def receive(queue):
        return json.loads((await queue.get())["text"])

    async with (
        web_socket(app, await ticket(a), rooms=True) as host,
        web_socket(app, await ticket(a)) as legacy,
        web_socket(app, await ticket(b), rooms=True) as unrelated,
    ):
        ready = {"v": 1, "type": "ready"}
        assert await receive(host) == ready | {"group_calls": True}
        assert await receive(legacy) == ready
        assert await receive(unrelated) == ready | {"group_calls": True}
        uid = (await api.post(P, headers=auth(a), json=create())).json()["room"]["id"]
        (await call(api, "start", uid, auth(a), str(uuid4()))).raise_for_status()
        assert await receive(host) == {"v": 1, "type": "room.changed"}
        await test_api.send_for_read(api, a, direct)
        for queue in (host, legacy, unrelated):
            assert (await receive(queue))["type"] == "chat.changed"


async def test_member_only_and_exclusion(app, api, users):
    a, b = users
    ea, eb = str(uuid4()), str(uuid4())
    chat = await group(api, a)
    data = create(chat, "members")
    assert (await api.post(P, headers=auth(b), json=data)).status_code == 403
    result = (await api.post(P, headers=auth(a), json=data)).raise_for_status().json()
    assert result == (await api.post(P, headers=auth(a), json=data)).json()
    uid = result["room"]["id"]
    code = result["code"]
    assert (await api.post(P + "/preview", headers=WEB, json={"code": code})).json()[
        "state"
    ] == "pending"
    assert (await call(api, "join", uid, auth(b), eb, code=code)).status_code == 404
    assert (
        await api.post(P + "/guest", headers=WEB, json={"code": code, "name": "X"})
    ).status_code == 404
    live = (await call(api, "start", uid, auth(a), ea)).raise_for_status().json()
    assert live["room"]["count"] == 1
    assert (await call(api, "join", uid, auth(a), eb)).status_code == 409
    peer = await join(api, a, chat, b)
    url = P + "/current?chat_id=" + chat["chat_id"]
    assert (await api.get(url, headers=auth(b))).json()["room"]["id"] == uid
    other = (await call(api, "join", uid, auth(b), eb)).raise_for_status().json()
    assert other["room"]["count"] == 2
    pid = other["room"]["self_id"]
    grant = jwt.decode(other["rtc"]["token"], "s" * 40, algorithms=["HS256"])
    assert grant["sub"] == pid and grant["video"]["room"] == "sc-" + uid
    assert grant["video"]["canPublishSources"] == ["microphone", "camera"]
    assert (await call(api, "end", uid, auth(b), eb)).status_code == 403
    g = app.apps["calls"].state.calls.groups
    assert await g.admit(UUID(uid), UUID(pid), False)
    assert not await g.admit(UUID(uid), UUID(pid), True)
    await g.sweep(UUID(uid))
    assert await g.admit(UUID(uid), UUID(pid), False)
    r = await api.post(f"chats/{chat['chat_id']}/leave", headers=membership(b, peer))
    r.raise_for_status()
    await g.sweep(UUID(uid))
    assert not await g.admit(UUID(uid), UUID(pid), False)
    assert (await call(api, "end", uid, auth(a), ea)).json()["room"] is None
    assert (await api.post(P + "/preview", headers=WEB, json={"code": code})).status_code == 404


async def test_revocation_removes_one_session_but_host_can_return(
    app, api, users, alice_other_device
):
    a, b = users
    chat = await group(api, a)
    await join(api, a, chat, b)
    uid = (await api.post(P, headers=auth(a), json=create(chat, "members"))).json()["room"]["id"]
    live = (await call(api, "start", uid, auth(a), str(uuid4()))).raise_for_status().json()
    (await call(api, "join", uid, auth(b), str(uuid4()))).raise_for_status()
    (await api.delete(f"sessions/{a['session_id']}", headers=auth(a))).raise_for_status()
    groups = app.apps["calls"].state.calls.groups
    await groups.sweep(UUID(uid))
    assert not await groups.admit(UUID(uid), UUID(live["room"]["self_id"]), False)
    peer = (await call(api, "snapshot", uid, auth(b), str(uuid4()))).json()["room"]
    assert peer["locked"] and peer["count"] == 1
    endpoint = str(uuid4())
    back = (
        (await call(api, "join", uid, auth(alice_other_device), endpoint)).raise_for_status().json()
    )
    assert back["room"]["host"] and not back["room"]["locked"]
    assert back["room"]["self_id"] != live["room"]["self_id"]
    (await call(api, "end", uid, auth(alice_other_device), endpoint)).raise_for_status()


@pytest.mark.parametrize("sweep", [True, False])
async def test_moderation_after_external_participant_joins_group(app, api, users, sweep):
    a, b = users
    chat = await group(api, a)
    ep = str(uuid4())
    created = (await api.post(P, headers=auth(a), json=create(chat, approval=False))).json()
    uid = created["room"]["id"]
    (await call(api, "start", uid, auth(a), ep)).raise_for_status()
    guest = (
        (await call(api, "join", uid, auth(b), str(uuid4()), code=created["code"]))
        .raise_for_status()
        .json()
    )
    assert not guest["room"]["chat_id"]
    pid = guest["room"]["self_id"]
    await join(api, a, chat, b)
    groups = app.apps["calls"].state.calls.groups
    if sweep:
        await groups.sweep(UUID(uid))
    (await call(api, "mute", uid, auth(a), ep, target=pid)).raise_for_status()
    (await call(api, "kick", uid, auth(a), ep, target=pid)).raise_for_status()
    assert not await groups.admit(UUID(uid), UUID(pid), False)


async def test_guest_lobby_link_and_permissions(app, api, users):
    a, b = users
    ea, eb = str(uuid4()), str(uuid4())
    result = (
        (await api.post(P, headers=auth(a), json=create(access="guests"))).raise_for_status().json()
    )
    uid = result["room"]["id"]
    code = result["code"]
    assert (
        await api.post(
            P + "/preview", headers=WEB | {"Origin": "https://other.invalid"}, json={"code": code}
        )
    ).status_code == 403
    assert (await call(api, "join", uid, auth(b), eb)).status_code == 404
    await call(api, "start", uid, auth(a), ea)
    token = (
        (await api.post(P + "/guest", headers=WEB, json={"code": code, "name": "Guest"}))
        .raise_for_status()
        .json()
    )
    guest = WEB | {"X-Room-Guest": token["guest_token"]}
    lobby = (await call(api, "join", uid, guest, eb)).raise_for_status().json()
    assert (
        lobby["rtc"] is None
        and lobby["room"]["status"] == "waiting"
        and not lobby["room"]["participants"]
    )
    assert (
        await call(api, "approve", uid, guest, eb, target=lobby["room"]["self_id"])
    ).status_code == 403
    assert (await call(api, "revoke", uid, auth(a), ea)).status_code == 200
    assert (await call(api, "join", uid, guest, eb)).status_code == 404
    code = (await call(api, "link", uid, auth(a), ea)).json()["code"]
    token = (await api.post(P + "/guest", headers=WEB, json={"code": code, "name": "Guest"})).json()
    guest = WEB | {"X-Room-Guest": token["guest_token"]}
    pid = (await call(api, "join", uid, guest, eb)).json()["room"]["self_id"]
    assert (await call(api, "approve", uid, auth(a), ea, target=pid)).status_code == 200
    assert (await call(api, "join", uid, guest, eb)).json()["rtc"]
    assert (await call(api, "revoke", uid, auth(a), ea)).status_code == 200
    assert (await call(api, "snapshot", uid, guest, eb)).json()["room"]["count"] == 2
    g = app.apps["calls"].state.calls.groups
    assert await g.admit(UUID(uid), UUID(pid), False)
    assert (await call(api, "screen", uid, auth(a), ea, enabled=True)).status_code == 200
    assert (await call(api, "watch", uid, guest, eb, enabled=True)).status_code == 200
    presenter = (await call(api, "allow", uid, auth(a), ea, target=pid, enabled=True)).json()[
        "room"
    ]
    assert presenter["viewers"] == [pid]
    assert await g.admit(UUID(uid), UUID(presenter["self_id"]), True)
    assert (await call(api, "kick", uid, auth(a), ea, target=pid)).status_code == 200
    assert not await g.admit(UUID(uid), UUID(pid), False)
    assert not await g.admit(UUID(uid), UUID(presenter["self_id"]), True)
    assert (await call(api, "join", uid, guest, eb, code=code)).status_code == 403


async def test_parallel_start_busy_and_expiry(app, api, users):
    a, b = users
    ea, eb = str(uuid4()), str(uuid4())
    chat = await group(api, a)
    await join(api, a, chat, b)
    results = await asyncio.gather(
        *(api.post(P, headers=auth(a), json=create(chat, "members")) for _ in range(3))
    )
    ids = {r.raise_for_status().json()["room"]["id"] for r in results}
    assert len(ids) == 1
    uid = ids.pop()
    direct = await test_api.open_direct(api, a, b)
    await test_api.send_for_read(api, a, direct)
    (await call(api, "start", uid, auth(a), ea)).raise_for_status()
    assert (await api.post("calls", headers=auth(a), json=dial(direct, ea))).json()[
        "code"
    ] == "call_busy"
    g = app.apps["calls"].state.calls.groups
    room, raw = await g.store.get(UUID(uid))
    room.connected()[0].expires = time() - 1
    assert await g.store.save(room, raw)
    await g.sweep(UUID(uid))
    assert (await api.get(P + "/current", headers=auth(a))).json()["room"] is None
    (await api.post("calls", headers=auth(a), json=dial(direct, ea))).raise_for_status()
    new = (await api.post(P, headers=auth(b), json=create())).json()["room"]
    assert (await call(api, "start", new["id"], auth(b), eb)).json()["code"] == "room_busy"


async def test_upgrade_waits_for_guest_without_account_reservation(app, api, users, monkeypatch):
    a, _ = users
    ep, visitor = str(uuid4()), str(uuid4())
    created = (await api.post(P, headers=auth(a), json=create(access="guests"))).json()
    uid = created["room"]["id"]
    (await call(api, "start", uid, auth(a), ep)).raise_for_status()
    token = (
        await api.post(P + "/guest", headers=WEB, json={"code": created["code"], "name": "Guest"})
    ).json()
    guest = WEB | {"X-Room-Guest": token["guest_token"]}
    lobby = (await call(api, "join", uid, guest, visitor)).raise_for_status().json()
    (
        await call(api, "approve", uid, auth(a), ep, target=lobby["room"]["self_id"])
    ).raise_for_status()
    (await call(api, "join", uid, guest, visitor)).raise_for_status()
    (await call(api, "leave", uid, auth(a), ep)).raise_for_status()
    store = app.apps["calls"].state.calls.groups.store
    assert not await store.db.exists(store.prefix + "busy:" + a["profile"]["account_id"])
    monkeypatch.setenv("SIMPLECHAT_REDIS_URL", os.environ["SIMPLECHAT_TEST_REDIS_URL"])
    # The integration stack assigns a fresh channel to every test.
    monkeypatch.setattr(check_calls_drain, "CHANNEL", store.channel)
    await store.db.set(store.drains[0], "1", ex=30)
    try:
        with pytest.raises(SystemExit, match="Дождитесь завершения активных групповых"):
            await check_calls_drain.main()
    finally:
        await store.db.delete(store.drains[0])


async def test_reservations_room_lock_transfer_and_rejoin(app, api, users, admin):
    a, b = users
    ea, eb, ec = [str(uuid4()) for _ in range(3)]
    result = (
        (await api.post(P, headers=auth(a), json=create(approval=False))).raise_for_status().json()
    )
    uid = result["room"]["id"]
    g = app.apps["calls"].state.calls.groups
    room, raw = await g.store.get(UUID(uid))
    room.limit = 2
    assert await g.store.save(room, raw)
    await g.store.db.set(g.store.drains[1], 1)
    assert (await call(api, "start", uid, auth(a), ea)).status_code == 409
    await g.store.db.delete(g.store.drains[1])
    live = (await call(api, "start", uid, auth(a), ea)).raise_for_status().json()
    assert await g.admit(UUID(uid), UUID(live["room"]["self_id"]), False, True)
    attempts = await asyncio.gather(
        *(
            call(api, "join", uid, auth(user), ep, code=result["code"])
            for user, ep in [(b, eb), (admin, ec)]
        )
    )
    assert sorted(r.status_code for r in attempts) == [200, 409]
    winner = next(i for i, r in enumerate(attempts) if r.status_code == 200)
    assert attempts[1 - winner].json()["code"] == "room_full"
    pid = attempts[winner].json()["room"]["self_id"]
    user, ep = [(b, eb), (admin, ec)][winner]
    (await call(api, "transfer", uid, auth(a), ea, target=pid)).raise_for_status()
    assert (await call(api, "end", uid, auth(a), ea)).status_code == 403
    (await call(api, "lock", uid, auth(user), ep, enabled=True)).raise_for_status()
    (await call(api, "leave", uid, auth(a), ea)).raise_for_status()
    assert (await api.get(P + "/current", headers=auth(a))).json()["room"] is None
    own = (await api.post(P, headers=auth(a), json=create())).raise_for_status().json()
    assert own["room"]["id"] != uid
    (await call(api, "end", own["room"]["id"], auth(a), ea)).raise_for_status()
    assert (await call(api, "join", uid, auth(a), ea, code=result["code"])).json()[
        "code"
    ] == "room_locked"
    (await call(api, "lock", uid, auth(user), ep, enabled=False)).raise_for_status()
    new = (await call(api, "join", uid, auth(a), ea, code=result["code"])).raise_for_status().json()
    assert live["room"]["self_id"] != new["room"]["self_id"]
    assert not await g.admit(UUID(uid), UUID(live["room"]["self_id"]), False, True)
    (await call(api, "end", uid, auth(user), ep)).raise_for_status()
    assert not await g.admit(UUID(uid), UUID(pid), False, True)


async def test_neutral_push_and_invite_recheck(app, api, users, service, provider):
    arrived = asyncio.Event()

    async def apple_push(request):
        response = await provider.respond(request)
        arrived.set()
        return response

    provider.apns.transport = httpx.MockTransport(apple_push)
    a, b = users
    await test_notifications.put(api, b)
    async with browser(app, "private_boris") as page:
        state = await bind(page, service.body | {"events": ORDINARY})
    direct = await test_api.open_direct(api, a, b)
    await test_api.send_for_read(api, a, direct)
    ep = str(uuid4())
    result = (await api.post(P, headers=auth(a), json=create())).raise_for_status().json()
    uid = result["room"]["id"]
    (await call(api, "start", uid, auth(a), ep)).raise_for_status()
    assert not service.messages and not provider.requests
    cmd = {"request_id": str(uuid4()), "account_id": b["profile"]["account_id"]}
    for _ in range(2):
        (await call(api, "invite", uid, auth(a), ep, **cmd)).raise_for_status()
    async with asyncio.timeout(5):
        await asyncio.gather(service.arrived.wait(), arrived.wait())
    assert len(service.messages) == len(provider.requests) == 1
    push = service.messages[0]
    assert push["kind"] == "room" and push["room_id"] == uid
    assert push["revision"] == state["revision"]
    assert set(push) == {"v", "kind", "room_id", "job_id", "revision", "binding_id"}
    apple = provider.requests[0]
    assert apple.headers["apns-push-type"] == "alert"
    assert result["code"].encode() not in apple.content
    assert json.loads(apple.content)["room_id"] == uid
    assert (await call(api, "snapshot", uid, auth(b), str(uuid4()))).status_code == 200
    (await call(api, "lock", uid, auth(a), ep, enabled=True)).raise_for_status()
    assert (await call(api, "snapshot", uid, auth(b), str(uuid4()))).status_code == 404


async def test_guest_decline_and_scope(app, api, users):
    a, b = users
    endpoint = str(uuid4())
    first, other = [
        (await api.post(P, headers=auth(user), json=create(access="guests", approval=False)))
        .raise_for_status()
        .json()
        for user in users
    ]
    uid = first["room"]["id"]
    token = (
        await api.post(P + "/guest", headers=WEB, json={"code": first["code"], "name": "Test"})
    ).json()
    guest = WEB | {"X-Room-Guest": token["guest_token"]}
    (await call(api, "start", uid, auth(a), endpoint)).raise_for_status()
    (await call(api, "start", other["room"]["id"], auth(b), endpoint)).raise_for_status()
    assert (
        await call(api, "join", other["room"]["id"], guest, endpoint, code=other["code"])
    ).status_code == 404
    lobby = (await call(api, "join", uid, guest, endpoint)).raise_for_status().json()
    assert not lobby["rtc"] and lobby["room"]["status"] == "waiting"
    (
        await call(api, "reject", uid, auth(a), endpoint, target=lobby["room"]["self_id"])
    ).raise_for_status()
    result = (await call(api, "snapshot", uid, guest, endpoint)).raise_for_status().json()
    assert result["room"]["status"] == "rejected" and not result["room"]["participants"]
    assert not result["room"]["count"] and not result["rtc"]
    assert (await call(api, "join", uid, guest, endpoint)).status_code == 403


async def test_private_admission_and_stale_ticket(app, api, users):
    a, _ = users
    endpoint = str(uuid4())
    uid = (await api.post(P, headers=auth(a), json=create())).json()["room"]["id"]
    live = (await call(api, "start", uid, auth(a), endpoint)).raise_for_status().json()
    body = {"room": "sc-" + uid, "identity": live["room"]["self_id"], "handshake": True}
    path = "/internal/group-calls/admit"
    headers = {"Authorization": "Bearer " + "g" * 40}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app.apps["calls"]), base_url="http://calls"
    ) as private:
        assert (await private.post(path, json=body)).status_code == 403
        token = {"Authorization": "Bearer " + live["rtc"]["token"]}
        assert (await private.post(path, json=body, headers=token)).status_code == 403
        assert (await private.post(path, json=body, headers=headers)).json() == {"allowed": True}
        assert not (await private.post(path, json=body | {"room": uid}, headers=headers)).json()[
            "allowed"
        ]
        (await call(api, "end", uid, auth(a), endpoint)).raise_for_status()
        assert not (await private.post(path, json=body, headers=headers)).json()["allowed"]


async def test_invite_to_group_does_not_grant_external_access_after_exit(app, api, users):
    a, b = users
    chat = await group(api, a)
    peer = await join(api, a, chat, b)
    direct = await test_api.open_direct(api, a, b)
    await test_api.send_for_read(api, a, direct)
    endpoint = str(uuid4())
    uid = (await api.post(P, headers=auth(a), json=create(chat))).json()["room"]["id"]
    (await call(api, "start", uid, auth(a), endpoint)).raise_for_status()
    (
        await call(api, "invite", uid, auth(a), endpoint, account_id=b["profile"]["account_id"])
    ).raise_for_status()
    (
        await api.post(f"chats/{chat['chat_id']}/leave", headers=membership(b, peer))
    ).raise_for_status()
    assert (await call(api, "join", uid, auth(b), str(uuid4()))).status_code == 404

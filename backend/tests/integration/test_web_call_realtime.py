"""Realtime owns presentation ACKs and short-lived browser ring reservations."""

import asyncio
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text

from simplechat.bootstrap import transport
from simplechat.bootstrap.calls import Calls
from simplechat.calls.api.models import WebPushClaim
from simplechat.calls.domain import Endpoint
from simplechat.calls.infrastructure.config import CallConfig
from tests.integration import test_calls
from tests.integration.test_api import auth, open_direct, send_for_read
from tests.integration.test_calls import VIDEO, dial, place, replicas
from tests.integration.test_groups import account, membership
from tests.integration.web_push import browser

api = test_calls.api
admin = test_calls.admin
users = test_calls.users
calls = test_calls.calls
pytestmark = pytest.mark.integration
CLAIM = "/internal/calls/web-push-claim"
RING = "/internal/web-push/ring"
VOIP = "/internal/voip/ring"


@pytest.fixture(autouse=True)
def pilot(monkeypatch, request):
    enabled = getattr(request, "param", True)
    monkeypatch.setenv("SIMPLECHAT_WEB_CALL_PUSH", "1" if enabled else "0")
    return enabled


def request_for(cid, user, web):
    return {
        "account_id": account(user),
        "call_id": cid,
        "session_id": web.headers["X-Session-Id"],
        "binding_id": str(uuid4()),
        "detailed": False,
    }


async def claim(data):
    return await transport.post("realtime", CLAIM, data)


async def test_visible_web_session_only_and_passive_presentation(app, api, users, identity_engine):
    alice, bob = users
    async with (
        browser(app, "private_boris") as one,
        browser(app, "private_boris") as two,
        browser(app, "private_alice") as caller,
    ):
        cid = await place(api, users, str(uuid4()))
        path = f"calls/{cid}/presented"
        headers = {"X-Call-Endpoint": str(uuid4())}
        assert (await api.post(path, headers=auth(bob) | headers)).status_code == 403
        assert (await caller.post(path, headers=headers)).status_code == 409
        assert (await one.post(path)).status_code == 422
        for bad in [{"Origin": "https://foreign.test"}, {"X-CSRF-Protection": "0"}]:
            assert (await one.post(path, headers=headers | bad)).status_code == 403
        first = request_for(cid, bob, one)
        second = request_for(cid, bob, two)
        assert not await claim(first | {"account_id": account(alice)})
        assert not await claim(first | {"session_id": bob["session_id"]})
        assert not await claim(first | {"session_id": caller.headers["X-Session-Id"]})
        assert (await two.get("calls/current", headers=headers)).json()["call"][
            "state"
        ] == "ringing"
        assert (await two.get(f"calls/{cid}", headers=headers)).json()["call"]["call_id"] == cid

        async with identity_engine.begin() as db:
            prior = await db.scalar(
                text("""
                UPDATE sessions SET last_user_activity_at=now()-interval '2 hours'
                WHERE id=:sid RETURNING last_user_activity_at
            """),
                {"sid": first["session_id"]},
            )
        for _ in range(2):
            assert (
                await one.post(path, headers=headers | {"X-User-Activity": "1"})
            ).status_code == 204
        async with identity_engine.begin() as db:
            assert (
                await db.scalar(
                    text("SELECT last_user_activity_at FROM sessions WHERE id=:sid"),
                    {"sid": first["session_id"]},
                )
                == prior
            )
        store, _ = replicas(app)
        room = await store.get(UUID(cid))
        assert not room.callee and not await store.acknowledged(room)
        assert await claim(first) is None
        grant = await claim(second)
        assert grant["caller_name"] is None and grant["requested_media"] == "audio"
        assert grant["job_id"] != cid
        # A late presentation suppresses even a retry owned by this browser.
        assert (await two.post(path, headers=headers)).status_code == 204
        assert not await claim(second | {"retry_token": grant["retry_token"]})


async def test_one_claim_and_one_owned_retry_across_two_replicas(app, api, users):
    _, bob = users
    async with browser(app, "private_boris") as tab, browser(app, "private_boris") as other:
        cid = await place(api, users, str(uuid4()))
        body = request_for(cid, bob, tab) | {"detailed": True}
        tokenless = WebPushClaim.model_validate(body)
        a, b = [Calls(store, CallConfig.load()) for store in replicas(app)]
        claims = await asyncio.gather(a.claim_web_push(tokenless), b.claim_web_push(tokenless))
        [winner] = [result for result in claims if result]
        assert winner.caller_name == "Alice"
        retry = body | {"retry_token": str(winner.retry_token)}
        for bad in [
            {"session_id": other.headers["X-Session-Id"]},
            {"binding_id": str(uuid4())},
            {"retry_token": str(uuid4())},
        ]:
            assert not await claim(retry | bad)
        again = WebPushClaim.model_validate(retry | {"detailed": False})
        claims = await asyncio.gather(a.claim_web_push(again), b.claim_web_push(again))
        [second] = [result for result in claims if result]
        assert second.job_id == winner.job_id and second.caller_name is None
        assert not await claim(body) and not await claim(retry)
        # Another session and another binding can receive the same invitation.
        assert (await claim(request_for(cid, bob, other)))["job_id"] != str(winner.job_id)


@pytest.mark.parametrize("event", ["answer", "cancel", "drain", "ack", "expiry", "replaced"])
async def test_concurrent_change_after_authorization_fences_claim(app, event):
    owner, other = replicas(app)
    a, b = [Endpoint.bind(uuid4(), uuid4(), True, uuid4()) for _ in range(2)]
    room, _ = await owner.create(a, b.account, uuid4(), uuid4(), uuid4())
    stale = await other.get(room.id)
    if event == "answer":
        await owner.accept(room, b)
    elif event == "cancel":
        assert await owner.change(room, None, "end")
    elif event == "drain":
        await owner.redis.set(owner.drain_key, "1", ex=5)
    elif event == "ack":
        assert await owner.web_presented(room, b.session)
    elif event == "expiry":
        await owner.redis.pexpire(owner.keys(room)[0], 500)
    elif event == "replaced":
        await owner.redis.set(owner.keys(room)[2], str(uuid4()), ex=30)
    assert await other.claim_web_ring(stale, b.session, uuid4()) is None
    if event in ("answer", "cancel", "drain", "replaced"):
        assert not await other.web_presented(stale, b.session)


async def test_web_claim_checks_current_privacy_revocation_and_pilot(
    app, api, users, identity_engine
):
    alice, bob = users
    async with browser(app, "private_boris") as tab, browser(app, "private_boris") as other:
        cid = await place(api, users, str(uuid4()))
        data = request_for(cid, bob, tab)
        limited = replace(CallConfig.load(), accounts=frozenset({UUID(account(alice))}))
        assert (
            await Calls(replicas(app)[0], limited).claim_web_push(WebPushClaim.model_validate(data))
            is None
        )
        chat = await open_direct(api, bob, alice)
        path = f"chats/{chat['chat_id']}/preferences"
        for muted in (True, False):
            (
                await api.patch(path, headers=membership(bob, chat), json={"muted": muted})
            ).raise_for_status()
            if muted:
                assert not await claim(data)
        async with identity_engine.begin() as db:
            await db.execute(
                text("UPDATE sessions SET revoked_at=now() WHERE id=:sid"),
                {"sid": data["session_id"]},
            )
        assert not await claim(data)
        valid = request_for(cid, bob, other)
        grant = await claim(valid)
        (await api.put("blocks/" + account(alice), headers=auth(bob))).raise_for_status()
        assert not await claim(valid | {"retry_token": grant["retry_token"]})
        assert (await api.get("calls/current", headers=auth(alice))).json()["call"] is None


@pytest.mark.parametrize(
    "pilot,slow", [(True, RING), (True, VOIP), (False, None)], indirect=["pilot"]
)
async def test_dispatch_deduplicates_and_isolates_both_channels(
    app, api, users, pilot, slow, monkeypatch
):
    alice, bob = users
    got = {path: asyncio.Event() for path in [RING, VOIP]}
    release = asyncio.Event()
    calls = []
    original = transport.post

    async def record(service, path, body):
        if path not in got:
            return await original(service, path, body)
        calls.append((path, body))
        got[path].set()
        if path == slow:
            await release.wait()

    monkeypatch.setattr(transport, "post", record)
    chat = await open_direct(api, alice, bob)
    await send_for_read(api, alice, chat)
    data = dial(chat, str(uuid4())) | {"requested_media": "video"}
    try:
        replies = await asyncio.gather(
            *[api.post("calls", headers=auth(alice) | VIDEO, json=data) for _ in range(2)]
        )
        first, second = [reply.raise_for_status().json()["call"] for reply in replies]
        assert first["call_id"] == second["call_id"]
        async with asyncio.timeout(4):
            await got[VOIP].wait()
            if pilot:
                await got[RING].wait()
    finally:
        release.set()
    if pilot:
        assert sorted(path for path, _ in calls) == [VOIP, RING]
        body = dict(calls)[RING]
        assert str(body["account_id"]) == account(bob) and str(body["call_id"]) == first["call_id"]
        assert body["requested_media"] == "video"
        assert body["expires_at"] - body["started_at"] == timedelta(seconds=30)
        assert (datetime.now(UTC) - body["started_at"]).total_seconds() >= 0.99
    else:
        assert [path for path, _ in calls] == [VOIP]
        async with browser(app, "private_boris") as web:
            cid = first["call_id"]
            assert await claim(request_for(cid, bob, web)) is None
            assert (
                await web.post(f"calls/{cid}/presented", headers={"X-Call-Endpoint": str(uuid4())})
            ).status_code == 403


async def test_stopped_replica_does_not_replay_pending_invites(app, api, users):
    alice, bob = users
    owner, other = replicas(app)
    first, replacement = [Calls(store, CallConfig.load()) for store in (owner, other)]
    chat = await open_direct(api, alice, bob)
    await send_for_read(api, alice, chat)
    actor = Endpoint.bind(UUID(account(alice)), UUID(alice["session_id"]), False, uuid4())
    request = (
        actor,
        UUID(account(bob)),
        UUID(chat["chat_id"]),
        UUID(chat["membership_id"]),
        uuid4(),
    )
    room, _ = await owner.create(*request)
    first.dispatch(room)
    assert len(first.pending) == 2
    await first.close()
    assert not first.pending and not replacement.pending
    assert await replacement.store.create(*request) == (room, False)


@pytest.mark.parametrize("role,path", [("realtime", CLAIM), ("notifications", RING)])
async def test_web_ring_internal_routes_have_dedicated_credentials(app, role, path):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://chat.test"
    ) as public:
        assert (await public.post(path, json={})).status_code == 404
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app.apps[role]), base_url="http://internal"
    ) as client:
        for name in ("SIMPLECHAT_INTERNAL_TOKEN", "SIMPLECHAT_VOIP_RPC_KEY"):
            assert (
                await client.post(path, json={}, headers={"X-Internal-Token": os.environ[name]})
            ).status_code == 403
        authorized = await client.post(
            path, json={}, headers={"X-Internal-Token": os.environ["SIMPLECHAT_WEB_CALL_RPC_KEY"]}
        )
        assert authorized.status_code == 422

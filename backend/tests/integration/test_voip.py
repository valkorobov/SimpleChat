"""Use the actual service routes and a local APNs transport. No outgoing pushes."""

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from simplechat.bootstrap import notifications, transport
from simplechat.notifications.infrastructure.persistence import VoIPDevice
from simplechat.notifications.infrastructure.worker import Database
from simplechat.shared.errors import AppError
from tests.integration import test_notifications
from tests.integration.test_api import ADMIN, Session, auth, open_direct, send_for_read
from tests.integration.test_groups import account
from tests.integration.test_notifications import TOKEN, Provider, put

pytestmark = pytest.mark.integration
api = test_notifications.api
admin = test_notifications.admin
users = test_notifications.users
alice_other_device = test_notifications.alice_other_device
provider = test_notifications.provider
database = test_notifications.database

PATH = "notifications/voip-device"
SECRET = "48" * 32


@pytest.fixture(autouse=True)
def calls_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIMPLECHAT_CALLS", "1")
    monkeypatch.setenv("SIMPLECHAT_VIDEO_CALLS", "1")
    monkeypatch.delenv("SIMPLECHAT_VIDEO_CALLS_ACCOUNTS", raising=False)
    monkeypatch.delenv("SIMPLECHAT_CALLS_ACCOUNTS", raising=False)
    monkeypatch.delenv("SIMPLECHAT_TURN_URLS", raising=False)
    monkeypatch.delenv("SIMPLECHAT_TURN_RELAY_ONLY", raising=False)


async def bind(
    api: httpx.AsyncClient, user: Session, token: str | None = TOKEN, secret: str = SECRET
) -> None:
    data = {"token": token, "device_secret": secret}
    assert (await api.put(PATH, headers=auth(user), json=data)).status_code == 204


async def verify(user: Session, secret: str = SECRET) -> None:
    data = {"session_id": user["session_id"], "device_secret": secret}
    assert await transport.post("notifications", "/internal/voip/verify", data) == {
        "account_id": account(user),
        "session_id": user["session_id"],
    }


def invite(user: Session, seconds: int = 30) -> dict:
    return {
        "call_id": str(uuid4()),
        "account_id": account(user),
        "expires_at": (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat(),
        "exclude_sessions": [],
    }


async def ring(data: dict) -> None:
    assert await transport.post("notifications", "/internal/voip/ring", data) is None


async def test_authentication_and_bindings(
    api: httpx.AsyncClient, app: FastAPI, users: tuple[Session, Session], database: Database
) -> None:
    alice, bob = users
    data = {"token": TOKEN, "device_secret": SECRET}
    assert (await api.put(PATH, json=data)).status_code == 401
    for bad in [{"token": "123"}, {"device_secret": "ab"}, {"account_id": account(bob)}]:
        r = await api.put(PATH, headers=auth(alice), json=data | bad)
        assert r.status_code == 422 and r.json() == {"code": "invalid_request"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://chat.test/v1/",
        headers={
            "X-SimpleChat-Client": "web",
            "Origin": "https://chat.test",
            "X-CSRF-Protection": "1",
        },
    ) as web:
        web.headers["X-Session-Id"] = (await web.post("sessions", json=ADMIN)).json()["session_id"]
        assert (await web.put(PATH, json=data)).status_code == 403
        assert (await web.delete(PATH)).status_code == 403
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app.apps["notifications"]),
        base_url="http://notifications",
        headers={"X-Internal-Token": os.environ["SIMPLECHAT_INTERNAL_TOKEN"]},
    ) as rpc:
        assert (await rpc.post("/internal/voip/ring", json=invite(alice))).status_code == 403
        assert (await rpc.post("/internal/voip/verify", json={})).status_code == 403

    await bind(api, alice)
    await verify(alice)
    async with database() as db:
        device = (await db.scalars(select(VoIPDevice))).one()
        assert bytes.fromhex(TOKEN) not in device.ciphertext
        assert device.secret_digest != bytes.fromhex(SECRET)
    # A reassigned PushKit token loses access to the previous account entirely.
    await bind(api, bob, TOKEN.upper(), "ff" * 32)
    with pytest.raises(AppError, match="forbidden"):
        await verify(alice)
    with pytest.raises(AppError, match="forbidden"):
        await verify(bob)
    await verify(bob, "ff" * 32)
    assert (await api.delete(PATH, headers=auth(bob))).status_code == 204
    with pytest.raises(AppError, match="forbidden"):
        await verify(bob, "ff" * 32)


async def test_disabled_provider(
    api: httpx.AsyncClient, admin: Session, provider: Provider
) -> None:
    data = {"token": TOKEN, "device_secret": SECRET}
    reply = await api.put(PATH, headers=auth(admin), json=data)
    assert reply.status_code == 503 and reply.json() == {"code": "push_unavailable"}
    with pytest.raises(AppError, match="forbidden"):
        await verify(admin)
    await bind(api, admin, None)
    await verify(admin)
    await ring(invite(admin))
    assert not provider.requests
    assert (await api.delete(PATH, headers=auth(admin))).status_code == 204


async def test_cold_launch_preserves_push_until_explicit_invalidation(
    api: httpx.AsyncClient, users: tuple[Session, Session], provider: Provider
) -> None:
    alice, _ = users
    pending = {"device_secret": SECRET}
    await bind(api, alice)
    assert (await api.put(PATH, headers=auth(alice), json=pending)).status_code == 204
    await ring(invite(alice))
    assert len(provider.requests) == 1
    await bind(api, alice, None)
    await verify(alice)
    await ring(invite(alice))
    assert len(provider.requests) == 1
    await bind(api, alice)
    changed = {"device_secret": "ab" * 32}
    assert (await api.put(PATH, headers=auth(alice), json=changed)).status_code == 204
    await ring(invite(alice))
    assert len(provider.requests) == 1
    await verify(alice, changed["device_secret"])


@pytest.mark.parametrize("video", [False, True])
async def test_live_call_only_wakes_the_dormant_iphone(
    api: httpx.AsyncClient,
    users: tuple[Session, Session],
    alice_other_device: Session,
    provider: Provider,
    monkeypatch: pytest.MonkeyPatch,
    video: bool,
) -> None:
    delivered = asyncio.Event()
    send = provider.apns.send_voip

    async def record(*args):
        response = await send(*args)
        delivered.set()
        return response

    monkeypatch.setattr(provider.apns, "send_voip", record)
    foreground, caller = users
    await bind(api, foreground, "fe" * 32)
    await bind(api, alice_other_device)
    chat = await open_direct(api, caller, foreground)
    await send_for_read(api, caller, chat)
    dial = {
        "request_id": str(uuid4()),
        "endpoint_id": str(uuid4()),
        "chat_id": chat["chat_id"],
        "membership_id": chat["membership_id"],
    }
    outgoing = auth(caller)
    if video:
        outgoing["X-Call-Video"] = "1"
        dial["requested_media"] = "video"
    active = (await api.post("calls", headers=outgoing, json=dial)).raise_for_status().json()
    cid = active["call"]["call_id"]
    headers = auth(foreground) | {"X-Call-Endpoint": str(uuid4())}
    seen = (await api.get("calls/current", headers=headers)).raise_for_status().json()
    assert seen["call"]["call_id"] == cid
    # Both JS clients saw the hint, but one was suspended on screen lock
    # before its native controller could present and poll this invitation.
    pending = auth(alice_other_device) | {"X-Call-Endpoint": str(uuid4())}
    assert (await api.get("calls/current", headers=pending)).json()["call"]["call_id"] == cid
    native = {
        "Authorization": f"Call {foreground['session_id']}:{SECRET}",
        "X-Call-Endpoint": headers["X-Call-Endpoint"],
    }
    assert (await api.get(f"calls/{cid}", headers=native)).json()["call"]["call_id"] == cid
    await asyncio.wait_for(delivered.wait(), 5)
    [request] = provider.requests
    assert request.url.path == "/3/device/" + TOKEN
    pushed = json.loads(request.content)
    assert pushed["call_id"] == cid
    assert pushed.get("requested_media") == ("video" if video else None)
    assert set(pushed) <= {"aps", "call_id", "expires_at", "requested_media"}
    locked = {
        "Authorization": f"Call {alice_other_device['session_id']}:{SECRET}",
        "X-Call-Endpoint": str(uuid4()),
        "X-Call-Video": "1",
    }
    action = {"request_id": str(uuid4()), "endpoint_id": locked["X-Call-Endpoint"]}
    answer = await api.post(f"calls/{cid}/accept", headers=locked, json=action)
    assert answer.raise_for_status().json()["call"]["selected"]
    assert answer.json()["call"]["answered_media"] == "audio"
    result = await api.post(
        f"calls/{cid}/ticket", headers=locked, json={"endpoint_id": action["endpoint_id"]}
    )
    assert result.raise_for_status().json()["video_enabled"] is video
    assert (await api.get("calls/current", headers=headers)).json()["call"] is None


async def test_once_per_invitation_and_unacknowledged_device(
    api: httpx.AsyncClient,
    users: tuple[Session, Session],
    alice_other_device: Session,
    provider: Provider,
    database: Database,
) -> None:
    alice, bob = users
    await bind(api, alice)
    await bind(api, alice_other_device, "fa" * 32)
    await bind(api, bob, "ab" * 32)
    await ring(invite(alice, -1))
    assert not provider.requests
    call = invite(alice)
    call["exclude_sessions"] = [alice_other_device["session_id"]]
    await asyncio.gather(ring(call), ring(call))
    await bind(api, alice)
    await ring(call)
    [request] = provider.requests
    assert request.url.path == "/3/device/" + TOKEN
    assert request.headers["apns-topic"] == "chat.example.voip"
    assert request.headers["apns-push-type"] == "voip"
    assert request.headers["apns-expiration"] == "0"
    assert request.headers["apns-priority"] == "10"
    assert json.loads(request.content) == {
        "aps": {},
        "call_id": call["call_id"],
        "expires_at": call["expires_at"],
    }
    provider.status = 503
    await ring(invite(alice))
    assert len(provider.requests) == 3
    async with database() as db:
        assert await db.scalar(text("SELECT count(*) FROM push_jobs")) == 0


async def test_stale_410_does_not_remove_new_registration_or_ordinary_push(
    api: httpx.AsyncClient,
    admin: Session,
    provider: Provider,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await put(api, admin)
    await bind(api, admin)
    provider.status = 410
    send = provider.apns.send_voip

    async def rotate(*args):
        response = await send(*args)
        await bind(api, admin, "ef" * 32)
        return response

    with monkeypatch.context() as patch:
        patch.setattr(provider.apns, "send_voip", rotate)
        await ring(invite(admin))
    await ring(invite(admin))
    await ring(invite(admin))
    assert [r.url.path for r in provider.requests] == [
        "/3/device/" + TOKEN,
        "/3/device/" + "ef" * 32,
    ]
    await verify(admin)
    async with database() as db:
        assert await db.scalar(text("SELECT count(*) FROM push_devices")) == 1
        assert await db.scalar(text("SELECT count(ciphertext) FROM voip_devices")) == 0


async def test_dormant_device_can_ring_until_session_revoked(
    api: httpx.AsyncClient,
    admin: Session,
    provider: Provider,
    database: Database,
    identity_engine: AsyncEngine,
) -> None:
    await bind(api, admin)
    async with identity_engine.begin() as conn:
        await conn.execute(text("UPDATE sessions SET access_expires_at = now()"))
    await verify(admin)
    await ring(invite(admin))
    assert len(provider.requests) == 1
    async with identity_engine.begin() as conn:
        await conn.execute(text("UPDATE sessions SET revoked_at = now()"))
    # A delayed Kafka revocation cannot preserve the ability to ring or accept.
    with pytest.raises(AppError, match="forbidden"):
        await verify(admin)
    await ring(invite(admin))
    assert len(provider.requests) == 1
    await notifications.prune(database)
    async with database() as db:
        assert await db.scalar(text("SELECT count(*) FROM voip_devices")) == 0

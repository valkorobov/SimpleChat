"""Use the actual service routes against a Go Notifications server with synthetic registration keys."""

import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text

from simplechat.bootstrap import transport
from simplechat.shared.errors import AppError
from tests.integration import test_notifications
from tests.integration.test_api import ADMIN, Session, auth
from tests.integration.test_groups import account
from tests.integration.test_notifications import TOKEN, Database

pytestmark = pytest.mark.integration
api = test_notifications.api
admin = test_notifications.admin
users = test_notifications.users
alice_other_device = test_notifications.alice_other_device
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


@pytest.mark.usefixtures("registration_keys")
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
        device = (await db.execute(text("SELECT * FROM voip_devices"))).one()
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


async def test_disabled_provider(api: httpx.AsyncClient, admin: Session) -> None:
    data = {"token": TOKEN, "device_secret": SECRET}
    reply = await api.put(PATH, headers=auth(admin), json=data)
    assert reply.status_code == 503 and reply.json() == {"code": "push_unavailable"}
    with pytest.raises(AppError, match="forbidden"):
        await verify(admin)
    await bind(api, admin, None)
    await verify(admin)
    await ring(invite(admin))
    assert (await api.delete(PATH, headers=auth(admin))).status_code == 204


@pytest.mark.usefixtures("registration_keys")
async def test_cold_launch_preserves_push_until_explicit_invalidation(api, users, database):
    alice, _ = users

    async def has_token():
        async with database() as db:
            return await db.scalar(text("SELECT ciphertext IS NOT NULL FROM voip_devices"))

    pending = {"device_secret": SECRET}
    await bind(api, alice)
    assert (await api.put(PATH, headers=auth(alice), json=pending)).status_code == 204
    assert await has_token()
    await bind(api, alice, None)
    await verify(alice)
    assert not await has_token()
    await bind(api, alice)
    changed = {"device_secret": "ab" * 32}
    assert (await api.put(PATH, headers=auth(alice), json=changed)).status_code == 204
    assert not await has_token()
    await verify(alice, changed["device_secret"])


async def test_dormant_device_can_verify_until_session_revoked(api, admin, identity_engine):
    await bind(api, admin, None)
    async with identity_engine.begin() as conn:
        await conn.execute(text("UPDATE sessions SET access_expires_at = now()"))
    await verify(admin)
    async with identity_engine.begin() as conn:
        await conn.execute(text("UPDATE sessions SET revoked_at = now()"))
    # Even before Kafka delivers the revocation, the installation can no longer accept.
    with pytest.raises(AppError, match="forbidden"):
        await verify(admin)

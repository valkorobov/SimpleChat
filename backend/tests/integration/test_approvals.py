"""Device proofs may approve a single login, never act as its initiator."""

import asyncio
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.integration import test_api
from tests.integration.test_api import Session, auth
from tests.integration.test_factors import LOGIN, change, codes, enroll
from tests.integration.test_recovery import start
from tests.webauthn_client import Authenticator

pytestmark = pytest.mark.integration
api, admin, users = test_api.api, test_api.admin, test_api.users


async def require_device(api: AsyncClient, alice: Session) -> Authenticator:
    key = Authenticator()
    (await enroll(api, alice, key, "device")).raise_for_status()
    assert (await change(api, alice, "approval_enable")).json()["code"] == "codes_required"
    await codes(api, alice)
    (await change(api, alice, "approval_enable")).raise_for_status()
    return key


async def test_device_approval_binds_grant_to_original_login_and_expires(
    api: AsyncClient, users: tuple, identity_engine: AsyncEngine
) -> None:
    alice, boris = users
    device = await require_device(api, alice)
    pending = (await api.post("sessions", json=LOGIN)).raise_for_status().json()
    assert set(pending) == {"request_id", "secret", "phrase", "expires_at"}
    root = "approvals/" + pending["request_id"]
    owner = (await api.get("approvals", headers=auth(alice))).json()
    assert (
        owner["required"]
        and owner["requests"][0]["phrase"] == pending["phrase"]
        and pending["secret"] not in str(owner)
    )
    assert (await api.post(root + "/reject", headers=auth(boris))).status_code == 403

    async def claim(secret: str = pending["secret"]):
        return await api.post(root + "/claim", json={"secret": secret})

    assert (await claim()).status_code == 409
    options = (await api.post(root + "/options")).raise_for_status().json()
    signed = device.sign(options)
    assert (await api.post(root + "/approve", json=signed)).status_code == 204
    assert (await api.post(root + "/approve", json=signed)).status_code == 403
    assert (await api.post(root + "/reject", headers=auth(alice))).status_code == 403
    assert (await claim("different")).status_code == 403
    results = await asyncio.gather(claim(), claim())
    assert sorted(r.status_code for r in results) == [200, 403]
    issued = next(r.json() for r in results if r.status_code == 200)
    assert (await api.get("factors", headers=auth(issued))).json()["restricted_until"] is None
    again = (await api.post("sessions", json=LOGIN)).json()
    async with identity_engine.begin() as conn:
        await conn.execute(text("UPDATE approval_requests SET expires_at=now()"))
    assert (await api.post(f"approvals/{again['request_id']}/options")).status_code == 403


async def test_lift_requires_a_separate_device_key_and_cannot_replay(
    api: AsyncClient, users: tuple
) -> None:
    alice = users[0]
    key, device = Authenticator(), Authenticator()
    (await enroll(api, alice, key)).raise_for_status()
    (await enroll(api, alice, device, "device")).raise_for_status()
    other = (await api.post("sessions", json=LOGIN)).raise_for_status().json()
    assert (await change(api, other, "emergency", target=str(uuid4()))).status_code == 403
    approval = (await api.post("approvals/lift", headers=auth(other))).raise_for_status().json()
    root = "approvals/" + approval["request_id"]
    assert approval["session_id"] == other["session_id"]
    opts = (await api.post(root + "/options")).json()
    assert (await api.post(root + "/approve", json=key.sign(opts))).status_code == 403
    signed = device.sign(opts)
    (await api.post(root + "/approve", json=signed)).raise_for_status()
    assert (await api.post(root + "/approve", json=signed)).status_code == 403
    assert (await api.get("factors", headers=auth(other))).json()["restricted_until"] is None


async def test_emergency_cancels_pending_access_and_recovery_only_once(
    api: AsyncClient, users: tuple
) -> None:
    alice = users[0]
    other = (await api.post("sessions", json=LOGIN)).json()
    key = await require_device(api, alice)
    attempt = await start(api, "device")
    challenge = (await api.post(f"recovery/{attempt.rid}/device-options")).json()
    (await api.post(f"recovery/{attempt.rid}/device", json=key.sign(challenge))).raise_for_status()
    pending = (await api.post("sessions", json=LOGIN)).json()
    rid = pending["request_id"]
    op = str(uuid4())
    current = (
        (await change(api, alice, "emergency", target=op)).raise_for_status().json()["session"]
    )
    assert (await api.get("me", headers=auth(other))).status_code == 401
    assert (await api.get("me", headers=auth(alice))).status_code == 401
    assert (await api.post(f"approvals/{rid}/options")).status_code == 403
    assert (await attempt.post("claim")).status_code == 400
    assert (await change(api, current, "emergency", target=op)).raise_for_status().json() == {}
    path = "approvals/review"
    initial = await api.get(path, headers=auth(current))
    assert initial.json() == {"id": op, "done": []}

    async def save(steps: list[int], finish: bool = False):
        return await api.put(
            path, headers=auth(current), json={"id": op, "done": steps, "finish": finish}
        )

    assert (await save([0, 2])).status_code == 204
    assert (await api.get(path, headers=auth(current))).json()["done"] == [0, 2]
    assert (await save([0, 2], True)).status_code == 422
    assert (await save([0, 1, 2, 3], True)).status_code == 204
    assert (await save([0, 1, 2, 3], True)).status_code == 409
    assert (await api.get(path, headers=auth(current))).json() is None
    kinds = [
        e["kind"] for e in (await api.get("security/events", headers=auth(current))).json()["items"]
    ]
    assert kinds.count("emergency") == 1 and kinds.count("emergency_completed") == 1
    assert "request_id" in (await api.post("sessions", json=LOGIN)).json()


async def test_security_rules_warn_once_and_keep_active_sessions(
    api: AsyncClient, users: tuple
) -> None:
    alice = users[0]
    for _ in range(4):
        (await api.post("sessions", json=LOGIN)).raise_for_status()
    events = (
        (await api.get("security/events", headers=auth(alice))).raise_for_status().json()["items"]
    )
    assert [e["count"] for e in events if e["kind"] == "suspicious"] == [3]

    assert (await api.delete("sessions/others", headers=auth(alice))).json() == {
        "code": "reauth_required"
    }
    body = {"target": None, "proof": {"password": "definitely-wrong"}}
    assert (await api.post("approvals/revoke", headers=auth(alice), json=body)).status_code == 403
    body["proof"]["password"] = LOGIN["password"]
    assert (await api.post("approvals/revoke", headers=auth(alice), json=body)).status_code == 204
    assert len((await api.get("sessions", headers=auth(alice))).json()["items"]) == 1


async def test_revoked_lift_disappears_immediately(api: AsyncClient, users: tuple) -> None:
    alice = users[0]
    (await enroll(api, alice, Authenticator(), "device")).raise_for_status()
    other = (await api.post("sessions", json=LOGIN)).json()
    request = (await api.post("approvals/lift", headers=auth(other))).json()
    (await api.delete("sessions/" + other["session_id"], headers=auth(alice))).raise_for_status()
    assert (await api.get("approvals", headers=auth(alice))).json()["requests"] == []
    assert (await api.post("approvals/" + request["request_id"] + "/options")).status_code == 403


async def test_emergency_racing_session_revoke_is_atomic(api: AsyncClient, users: tuple) -> None:
    alice = users[0]
    extra = (await api.post("sessions", json=LOGIN)).json()
    emergency, revoked = await asyncio.gather(
        change(api, alice, "emergency", target=str(uuid4())),
        api.delete("sessions/" + extra["session_id"], headers=auth(alice)),
    )
    assert emergency.status_code == 200 and revoked.status_code in {204, 401}
    assert (await api.get("me", headers=auth(extra))).status_code == 401

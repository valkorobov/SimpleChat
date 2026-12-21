"""Exercise signed recovery requests against PostgreSQL and ordinary auth boundaries."""

import asyncio
import base64
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pyotp
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from httpx import AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.integration import test_api
from tests.integration.test_api import PASSWORD, Session, auth, invite, register
from tests.webauthn_client import Authenticator

pytestmark = pytest.mark.integration
api = test_api.api
admin = test_api.admin
users = test_api.users
PROOF = {"proof": {"password": PASSWORD}}
NEW = "new-password-for-recovery"


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


@dataclass
class Initiator:
    api: AsyncClient
    rid: str
    key: Ed25519PrivateKey

    def envelope(self, action: str, **fields: Any) -> dict[str, str]:
        payload = json.dumps(fields, ensure_ascii=False)
        signed = f"simplechat-recovery-v1\n{self.rid}\n{action}\n{payload}".encode()
        return {"payload": payload, "signature": b64(self.key.sign(signed))}

    async def post(self, action: str, **fields: Any) -> Response:
        return await self.api.post(
            f"recovery/{self.rid}/{action}", json=self.envelope(action, **fields)
        )


async def start(
    api: AsyncClient, method: str = "code", purpose: str = "full", login: str = "private_alice"
) -> Initiator:
    key = Ed25519PrivateKey.generate()
    body = {
        "login": login,
        "public_key": b64(key.public_key().public_bytes_raw()),
        "purpose": purpose,
        "method": method,
    }
    started = (await api.post("recovery/start", json=body)).raise_for_status().json()
    assert set(started) == {"request_id", "phrase", "expires_at"}
    return Initiator(api, started["request_id"], key)


async def issue(api: AsyncClient, user: Session, *, confirm: bool = True) -> list[str]:
    created = (
        (await api.post("recovery/codes", headers=auth(user), json=PROOF)).raise_for_status().json()
    )
    assert len(set(created["codes"])) == 10
    if confirm:
        saved = await api.post(
            "recovery/codes/confirm", headers=auth(user), json={"batch_id": created["batch_id"]}
        )
        assert saved.status_code == 204
    return created["codes"]


async def overview(api: AsyncClient, user: Session) -> dict[str, Any]:
    return (await api.get("recovery", headers=auth(user))).raise_for_status().json()


async def test_code_consumption_is_atomic_session_is_scoped_and_confirmation_replaces_old_codes(
    api: AsyncClient, users: tuple[Session, Session]
) -> None:
    alice, _ = users
    old = await issue(api, alice)
    staged = await issue(api, alice, confirm=False)
    summary = await overview(api, alice)
    assert summary["remaining"] == 10 and old[0] not in json.dumps(summary)
    left, right = await start(api), await start(api)
    assert (await left.post("claim", code=staged[0])).status_code == 400
    # A signature for the other request must not consume this one-time code.
    forged = await api.post(f"recovery/{right.rid}/claim", json=left.envelope("claim", code=old[0]))
    assert forged.status_code == 400
    replies = await asyncio.gather(
        left.post("claim", code=old[0]), right.post("claim", code=old[0])
    )
    assert sorted(r.status_code for r in replies) == [200, 400]
    chosen = next(i for i, r in enumerate(replies) if r.is_success)
    setup = replies[chosen].json()
    winner = (left, right)[chosen]
    assert setup["password_required"] and not setup["passkey_required"]
    assert (await overview(api, alice))["remaining"] == 9
    bearer = {"Authorization": "Bearer " + setup["session"], "X-Session-Id": winner.rid}
    for path in ("chats", "me", "recovery"):
        assert (await api.get(path, headers=bearer)).status_code == 401
    assert (await api.post("sessions/ws-tickets", headers=bearer)).status_code == 401
    refresh = {"refresh_token": setup["session"], "refresh_request_id": str(uuid4())}
    assert (await api.post("sessions/refresh", json=refresh)).status_code == 401
    assert (await winner.post("cancel")).status_code == 204
    assert (
        await winner.post("finish", session=setup["session"], saved=True, password=NEW)
    ).status_code == 400
    later = await start(api)
    assert (await later.post("claim", code=old[0])).status_code == 400
    new = await issue(api, alice)
    fresh = await start(api)
    assert (await fresh.post("claim", code=old[1])).status_code == 400
    assert (await fresh.post("claim", code=new[0])).status_code == 200


async def test_full_recovery_rotates_credentials_only_at_finish(
    api: AsyncClient, users: tuple[Session, Session]
) -> None:
    alice, _ = users
    codes = await issue(api, alice)
    request = await start(api)
    setup = (await request.post("claim", code=codes[0])).raise_for_status().json()
    token = setup["session"]
    assert (
        await request.post("finish", session=token, saved=False, password=NEW)
    ).status_code == 422
    assert (
        await request.post("finish", session=token, saved=True, password=PASSWORD)
    ).status_code == 422
    assert (await api.get("me", headers=auth(alice))).is_success
    assert (
        await request.post("finish", session=token, saved=True, password=NEW)
    ).status_code == 204
    assert (
        await request.post("finish", session=token, saved=True, password=NEW)
    ).status_code == 400
    assert (await api.get("me", headers=auth(alice))).status_code == 401
    login = {"login": "private_alice", "password": PASSWORD}
    assert (await api.post("sessions", json=login)).status_code == 401
    new = (await api.post("sessions", json={**login, "password": NEW})).raise_for_status().json()
    assert new["profile"] == alice["profile"] and (await overview(api, new))["remaining"] == 10
    other = await start(api)
    assert (await other.post("claim", code=codes[1])).status_code == 400
    assert (await other.post("claim", code=setup["codes"][0])).status_code == 200
    assert (
        await api.post(f"recovery/requests/{other.rid}/cancel", headers=auth(new))
    ).status_code == 204


async def test_contact_consent_votes_wait_and_owner_cancellation(
    api: AsyncClient, users: tuple[Session, Session], admin: Session, identity_engine: AsyncEngine
) -> None:
    alice, boris = users
    owner = alice["profile"]["account_id"]
    code = await invite(api, admin, 2)
    contacts = [boris] + [
        (await register(api, code, name)).raise_for_status().json() for name in ("clara", "denis")
    ]
    for contact in contacts:
        invited = await api.post(
            "recovery/contacts",
            headers=auth(alice),
            json={**PROOF, "account_id": contact["profile"]["account_id"]},
        )
        assert invited.status_code == 204
    incomplete = await start(api, "contacts")
    assert (await incomplete.post("status")).json() == {"approved": False, "ready_at": None}
    for contact in contacts:
        assert not (await overview(api, contact))["votes"]
        accepted = await api.post(
            f"recovery/contacts/{owner}/accept", headers=auth(contact), json=PROOF
        )
        assert accepted.status_code == 204
    request = await start(api, "contacts")
    duplicate = await start(api, "contacts")
    missing = await start(api, "contacts", login="not_here")
    assert (await duplicate.post("status")).json() == (await missing.post("status")).json()
    [visible] = (await overview(api, alice))["requests"]
    assert visible["request_id"] == request.rid
    for contact in contacts:
        [vote] = (await overview(api, contact))["votes"]
        assert vote["phrase"] == visible["phrase"] and vote["owner"] == alice["profile"]

    async def vote_as(i: int, decision: str = "approve") -> None:
        result = await api.post(
            f"recovery/requests/{request.rid}/{decision}", headers=auth(contacts[i]), json=PROOF
        )
        assert result.status_code == 204

    await vote_as(0)
    await vote_as(0)
    assert (await request.post("status")).json()["ready_at"] is None
    await vote_as(1)
    first = (await request.post("status")).json()["ready_at"]
    assert first and (await request.post("claim")).status_code == 400
    await vote_as(2)
    await vote_as(0, "withdraw")
    assert (await request.post("status")).json()["ready_at"] == first
    await vote_as(1, "withdraw")
    assert (await request.post("status")).json()["ready_at"] is None
    await vote_as(1)
    assert datetime.fromisoformat(
        (await request.post("status")).json()["ready_at"]
    ) > datetime.fromisoformat(first)
    async with identity_engine.begin() as writer:
        await writer.execute(
            text("UPDATE recovery_requests SET ready_at=now() WHERE request_id=:rid"),
            {"rid": UUID(request.rid)},
        )
    assert (await request.post("status")).json()["approved"]
    fake = Initiator(api, request.rid, duplicate.key)
    assert (await fake.post("claim")).status_code == 400
    setup = (await request.post("claim")).raise_for_status().json()
    cancel = await api.post(f"recovery/requests/{request.rid}/cancel", headers=auth(alice))
    assert cancel.status_code == 204
    assert (
        await request.post("finish", session=setup["session"], saved=True, password=NEW)
    ).status_code == 400
    assert (await api.get("me", headers=auth(alice))).is_success


async def enroll(api: AsyncClient, alice: Session, kind: str) -> Authenticator:
    key = Authenticator()
    opts = await api.post(
        "factors/change", headers=auth(alice), json={"action": kind + "_start", **PROOF}
    )
    proof = key.register(opts.raise_for_status().json()["options"])
    result = await api.post(
        "factors/change",
        headers=auth(alice),
        json={"action": kind + "_finish", "name": "Test", "proof": proof},
    )
    result.raise_for_status()
    return key


async def test_device_approval_bound_to_request_and_full_recovery_clears_previous_keys(
    api: AsyncClient, users: tuple[Session, Session]
) -> None:
    alice, _ = users
    passkey = await enroll(api, alice, "key")
    device = await enroll(api, alice, "device")
    req = await start(api, "device")
    second = await start(api, "device")
    options = (await api.post(f"recovery/{req.rid}/device-options")).raise_for_status().json()
    assert (await req.post("claim")).status_code == 400
    denied = await api.post(f"recovery/{req.rid}/device", json=passkey.sign(options))
    assert denied.status_code == 400
    signed = device.sign(options)
    assert (await api.post(f"recovery/{second.rid}/device", json=signed)).status_code == 400
    assert (await api.post(f"recovery/{req.rid}/device", json=signed)).status_code == 204
    assert (await second.post("claim")).status_code == 400
    setup = (await req.post("claim")).raise_for_status().json()
    assert (
        await req.post("finish", session=setup["session"], saved=True, password=NEW)
    ).status_code == 204
    new = (
        (await api.post("sessions", json={"login": "private_alice", "password": NEW}))
        .raise_for_status()
        .json()
    )
    status = (await api.get("factors", headers=auth(new))).raise_for_status().json()
    assert status["keys"] == []


async def test_totp_only_recovery_requires_current_passkey_and_retains_password_and_device(
    api: AsyncClient, users: tuple[Session, Session]
) -> None:
    alice, _ = users
    codes = await issue(api, alice)
    key = await enroll(api, alice, "key")
    await enroll(api, alice, "device")
    challenge = (
        (
            await api.post(
                "factors/change", headers=auth(alice), json={"action": "totp_start", **PROOF}
            )
        )
        .raise_for_status()
        .json()
    )
    finish = await api.post(
        "factors/change",
        headers=auth(alice),
        json={
            "action": "totp_finish",
            "proof": {
                "challenge_id": challenge["challenge_id"],
                "totp": pyotp.TOTP(challenge["secret"]).now(),
            },
        },
    )
    finish.raise_for_status()
    request = await start(api, purpose="totp")
    setup = (await request.post("claim", code=codes[0])).raise_for_status().json()
    assert not setup["password_required"] and setup["passkey_required"]
    fresh = pyotp.TOTP(setup["totp_secret"])
    body = {"session": setup["session"], "saved": True, "totp": fresh.now()}
    assert (await request.post("finish", **body)).status_code == 403
    sign = key.sign(
        {"challenge_id": setup["passkey_challenge_id"], "options": setup["passkey_options"]}
    )
    assert (await request.post("finish", **body, **sign, password=NEW)).status_code == 400
    assert (await request.post("finish", **body, **sign)).status_code == 204
    assert (await api.get("me", headers=auth(alice))).status_code == 401
    proof = {
        "login": "private_alice",
        "password": PASSWORD,
        "totp": fresh.at(datetime.now(UTC) + timedelta(seconds=30)),
    }
    logged = (await api.post("sessions", json=proof)).raise_for_status().json()
    status = (await api.get("factors", headers=auth(logged))).raise_for_status().json()
    assert len(status["keys"]) == 2 and status["totp_enabled"]


async def test_passwordless_full_recovery_requires_new_verified_passkey(
    api: AsyncClient, users: tuple[Session, Session]
) -> None:
    alice, _ = users
    codes = await issue(api, alice)
    key = await enroll(api, alice, "key")
    options = (
        (
            await api.post(
                "factors/options", headers=auth(alice), json={"action": "password_disable"}
            )
        )
        .raise_for_status()
        .json()
    )
    disabled = await api.post(
        "factors/change",
        headers=auth(alice),
        json={"action": "password_disable", "proof": key.sign(options)},
    )
    disabled.raise_for_status()
    req = await start(api)
    setup = (await req.post("claim", code=codes[0])).raise_for_status().json()
    assert not setup["password_required"] and setup["passkey_required"]
    assert (
        await req.post("finish", session=setup["session"], password=NEW, saved=True)
    ).status_code == 400
    opts = {"challenge_id": setup["passkey_challenge_id"], "options": setup["passkey_options"]}
    same_key = Authenticator()
    same_key.key = key.key
    for existing in (key, same_key):
        duplicate = await req.post(
            "finish", session=setup["session"], saved=True, **existing.register(opts)
        )
        assert duplicate.status_code == 409 and duplicate.json()["code"] == "key_registered"
    # A rejected replacement must leave the previous credential and request intact.
    login = (await api.post("passkeys/options")).raise_for_status().json()
    assert (await api.post("passkeys/login", json=key.sign(login))).status_code == 200
    replacement = Authenticator()
    proof = replacement.register(opts)
    assert (
        await req.post("finish", session=setup["session"], saved=True, **proof)
    ).status_code == 204
    assert (
        await api.post("sessions", json={"login": "private_alice", "password": PASSWORD})
    ).status_code == 401
    for candidate, status in ((key, 403), (replacement, 200)):
        opts = (await api.post("passkeys/options")).raise_for_status().json()
        assert (await api.post("passkeys/login", json=candidate.sign(opts))).status_code == status


async def test_owner_cancellation_and_completion_serialize_on_the_same_request(
    api: AsyncClient, users: tuple[Session, Session]
) -> None:
    alice, _ = users
    codes = await issue(api, alice)
    request = await start(api)
    setup = (await request.post("claim", code=codes[0])).raise_for_status().json()
    cancel, finish = await asyncio.gather(
        api.post(f"recovery/requests/{request.rid}/cancel", headers=auth(alice)),
        request.post("finish", session=setup["session"], password=NEW, saved=True),
    )
    assert cancel.is_success != finish.is_success
    old = await api.get("me", headers=auth(alice))
    assert old.is_success == cancel.is_success
    new = await api.post("sessions", json={"login": "private_alice", "password": NEW})
    assert new.is_success == finish.is_success

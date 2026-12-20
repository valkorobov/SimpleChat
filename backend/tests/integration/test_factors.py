"""Passkey, password and TOTP transitions through the public HTTP boundary."""

import asyncio
from datetime import UTC, datetime
from typing import Any

import pyotp
import pytest
from httpx import AsyncClient, Response

from simplechat.shared.runtime import SystemClock
from tests.integration import test_api
from tests.integration.test_api import PASSWORD, auth
from tests.webauthn_client import Authenticator

api, admin, users = test_api.api, test_api.admin, test_api.users

pytestmark = pytest.mark.integration
Credentials = dict[str, Any]
LOGIN = {"login": "private_alice", "password": PASSWORD}


@pytest.fixture(autouse=True)
def stable_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(UTC)
    monkeypatch.setattr(SystemClock, "now", lambda self: now)


async def change(
    api: AsyncClient, user: Credentials, action: str, proof: Credentials | None = None, **extra: Any
) -> Response:
    return await api.post(
        "factors/change",
        headers=auth(user),
        json={"action": action, "proof": proof or {"password": PASSWORD}, **extra},
    )


async def proof(
    api: AsyncClient, user: Credentials, key: Authenticator, action: str, **extra: Any
) -> Credentials:
    challenge = await api.post(
        "factors/options", headers=auth(user), json={"action": action, **extra}
    )
    return key.sign(challenge.raise_for_status().json())


async def enroll(
    api: AsyncClient, user: Credentials, key: Authenticator, kind: str = "key"
) -> Response:
    step = (await change(api, user, kind + "_start")).raise_for_status().json()
    return await change(api, user, kind + "_finish", key.register(step["options"]), name="Laptop")


async def codes(api: AsyncClient, user: Credentials) -> None:
    issued = await api.post(
        "recovery/codes", headers=auth(user), json={"proof": {"password": PASSWORD}}
    )
    batch = issued.raise_for_status().json()
    assert len(batch["codes"]) == 10
    (
        await api.post(
            "recovery/codes/confirm", headers=auth(user), json={"batch_id": batch["batch_id"]}
        )
    ).raise_for_status()


async def test_totp_never_issues_partial_tokens_and_rejects_reuse(
    api: AsyncClient, users: tuple
) -> None:
    owner, other = users
    started = (await change(api, owner, "totp_start")).raise_for_status().json()
    generator = pyotp.TOTP(started["secret"])
    now = int(SystemClock().now().timestamp())
    initial = generator.at(now - 30)
    confirm = {"challenge_id": started["challenge_id"], "totp": initial}
    assert (await change(api, other, "totp_finish", confirm)).status_code == 403
    (await change(api, owner, "totp_finish", confirm)).raise_for_status()
    assert (await change(api, owner, "totp_finish", confirm)).status_code == 403
    denied = await api.post("sessions", json=LOGIN)
    assert denied.json() == {"code": "totp_required"} and "set-cookie" not in denied.headers
    assert (await api.post("sessions", json={**LOGIN, "totp": initial})).status_code == 401
    pair = await asyncio.gather(
        *(api.post("sessions", json={**LOGIN, "totp": generator.at(now)}) for _ in range(2))
    )
    assert sorted(r.status_code for r in pair) == [200, 401]
    limited = next(r.json() for r in pair if r.status_code == 200)
    assert (await change(api, limited, "totp_remove")).json() == {"code": "session_restricted"}
    removed = (
        (
            await change(
                api, owner, "totp_remove", {"password": PASSWORD, "totp": generator.at(now + 30)}
            )
        )
        .raise_for_status()
        .json()["session"]
    )
    assert (
        removed["session_id"] == owner["session_id"]
        and removed["access_token"] != owner["access_token"]
    )
    for s in (owner, limited):
        assert (await api.get("factors", headers=auth(s))).status_code == 401
    (await api.post("sessions", json=LOGIN)).raise_for_status()


async def test_passkey_assertions_are_single_use_uv_and_action_bound(
    api: AsyncClient, users: tuple
) -> None:
    owner = users[0]
    for bad in (Authenticator(uv=False), Authenticator(origin="https://other.test")):
        assert (await enroll(api, owner, bad)).status_code == 403
    assert (await enroll(api, owner, Authenticator(backup=True), "device")).status_code == 409
    trusted = Authenticator()
    (await enroll(api, owner, trusted, "device")).raise_for_status()
    key = Authenticator()
    (await enroll(api, owner, key)).raise_for_status()
    options = (await api.post("passkeys/options")).raise_for_status().json()
    assert (await api.post("passkeys/login", json=trusted.sign(options))).status_code == 403
    data = key.sign(options)
    (await api.post("passkeys/login", json=data)).raise_for_status()
    assert (await api.post("passkeys/login", json=data)).status_code == 403
    signed = await proof(api, owner, key, "password_disable")
    assert (await change(api, owner, "totp_start", signed)).json() == {"code": "invalid_challenge"}
    assert (await change(api, owner, "password_disable", signed)).json() == {
        "code": "codes_required"
    }
    await codes(api, owner)
    assert (await change(api, owner, "password_disable", signed)).json() == {
        "code": "invalid_challenge"
    }


async def test_passkey_only_retains_dormant_totp_and_rotates_sessions(
    api: AsyncClient, users: tuple
) -> None:
    owner = users[0]
    key = Authenticator()
    (await enroll(api, owner, key)).raise_for_status()
    await codes(api, owner)
    started = (await change(api, owner, "totp_start")).raise_for_status().json()
    generator = pyotp.TOTP(started["secret"])
    (
        await change(
            api,
            owner,
            "totp_finish",
            {
                "totp": generator.at(int(SystemClock().now().timestamp()) - 30),
                "challenge_id": started["challenge_id"],
            },
        )
    ).raise_for_status()
    signed = await proof(api, owner, key, "password_disable")
    current = (
        (await change(api, owner, "password_disable", signed)).raise_for_status().json()["session"]
    )
    status = (await api.get("factors", headers=auth(current))).raise_for_status().json()
    assert not status["password_enabled"] and status["totp_enabled"]
    assert (await api.post("sessions", json=LOGIN)).status_code == 401
    assert (
        await change(api, current, "totp_remove", await proof(api, current, key, "totp_remove"))
    ).status_code == 409
    options = (await api.post("passkeys/options")).raise_for_status().json()
    (await api.post("passkeys/login", json=key.sign(options))).raise_for_status()
    signed = await proof(api, current, key, "password_enable")
    new = "another-test-password"
    assert (
        await change(api, current, "password_enable", signed, new_password=new)
    ).status_code == 403
    (
        await change(
            api,
            current,
            "password_enable",
            signed,
            new_password=new,
            code=generator.at(SystemClock().now()),
        )
    ).raise_for_status()
    assert (await api.post("sessions", json=LOGIN)).status_code == 401
    assert (await api.post("sessions", json={**LOGIN, "password": new})).json() == {
        "code": "totp_required"
    }


async def test_key_rename_and_revocation_require_an_independent_login(
    api: AsyncClient, users: tuple
) -> None:
    owner, other = users
    key = Authenticator()
    (await enroll(api, owner, key)).raise_for_status()
    target = (await api.get("factors", headers=auth(owner))).json()["keys"][0]["id"]
    outsider = await change(api, other, "key_remove", target=target)
    assert outsider.status_code == 404
    signed = await proof(api, owner, key, "key_rename", target=target)
    (
        await change(api, owner, "key_rename", signed, name="Office", target=target)
    ).raise_for_status()
    assert (await api.get("factors", headers=auth(owner))).json()["keys"][0]["name"] == "Office"
    invalid = await proof(api, owner, key, "key_remove", target=target)
    assert (await change(api, owner, "key_remove", invalid, target=target)).status_code == 403
    before = await api.post("sessions", json=LOGIN)
    (await change(api, owner, "key_remove", target=target)).raise_for_status()
    assert (await api.get("factors", headers=auth(before.json()))).status_code == 401
    challenge = (await api.post("passkeys/options")).json()
    assert (await api.post("passkeys/login", json=key.sign(challenge))).status_code == 403


async def test_password_change_invalidates_pending_confirmation(
    api: AsyncClient, users: tuple
) -> None:
    owner = users[0]
    pending = (await change(api, owner, "totp_start")).json()
    new_password = "test-password-replacement"
    changed = (
        (await change(api, owner, "password_change", new_password=new_password))
        .raise_for_status()
        .json()["session"]
    )
    assert (
        await change(
            api, changed, "totp_finish", {"totp": "000000", "challenge_id": pending["challenge_id"]}
        )
    ).json() == {"code": "invalid_challenge"}
    assert (await api.post("sessions", json=LOGIN)).status_code == 401
    (await api.post("sessions", json={**LOGIN, "password": new_password})).raise_for_status()

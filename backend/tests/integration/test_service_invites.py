"""Management of invitations to the service on a real, isolated Identity database."""

import asyncio
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from simplechat.bootstrap.services import Services
from simplechat.identity.infrastructure.persistence.repositories import SqlAccountStore
from simplechat.shared.errors import AppError
from tests.integration import test_api
from tests.integration.test_api import PASSWORD, auth, register

pytestmark = pytest.mark.integration
api, users, admin = test_api.api, test_api.users, test_api.admin


async def change(api, admin, user, quota=5, version=0, enabled=True, name=None):
    account = user["profile"]
    return await api.put(
        "invites/grants/" + account["account_id"],
        headers=auth(admin),
        json={
            "username": name or account["username"],
            "enabled": enabled,
            "quota": quota,
            "expected_version": version,
        },
    )


async def issue(api, user, count=1, **fields):
    return await api.post("invites", headers=auth(user), json={"max_uses": count, **fields})


async def access(api, user):
    return (await api.get("invites/access", headers=auth(user))).raise_for_status().json()


async def policy(api, user, value, version=1):
    return await api.put(
        "invites/policy",
        headers=auth(user),
        json={"issuance_enabled": value, "expected_version": version},
    )


async def test_quota_and_private_history(api, admin, users, identity_engine):
    alice, boris = users
    uid = alice["profile"]["account_id"]
    assert (await access(api, alice))["role"] == "none"
    assert (await change(api, admin, alice, name="boris")).json()["code"] == "invite_target_changed"
    assert (await change(api, admin, alice)).raise_for_status().json()["available"] == 5
    request_id = str(uuid4())
    item = (await issue(api, alice, 3, request_id=request_id)).raise_for_status().json()
    key = item["invite_id"]
    retry = await issue(api, alice, 3, request_id=request_id)
    assert retry.status_code == 409 and retry.json() == {"code": "invite_request_repeated"}
    lookup = await api.get("invites", headers=auth(alice), params={"request_id": request_id})
    assert [r["invite_id"] for r in lookup.raise_for_status().json()["items"]] == [key]
    assert item["code"] not in lookup.text
    assert (await access(api, alice))["reserved"] == 3
    assert (await change(api, admin, alice, 2, 1)).json()["code"] == "invite_quota_too_low"
    assert (await change(api, admin, alice, 3, 1)).raise_for_status().json()["available"] == 0
    assert (await change(api, admin, alice, 5, 1)).json()["code"] == "invite_conflict"
    assert (await change(api, admin, alice, 5, 2)).status_code == 200

    payload = {
        "invite_id": str(uuid4()),
        "code": item["code"],
        "login": "other_login",
        "username": "other_name",
        "display_name": "Guest",
        "password": PASSWORD,
    }
    denied = await api.post("registrations", json=payload)
    assert denied.status_code == 400 and denied.json() == {"code": "invalid_invite"}
    payload["invite_id"] = key
    for conflict in ({"login": "private_alice"}, {"username": "boris"}):
        assert (await api.post("registrations", json=payload | conflict)).status_code == 409
    assert (await api.post("registrations", json=payload)).status_code == 201
    assert (await api.post("registrations", json=payload)).status_code == 409
    guest = (await register(api, item["code"], "guest")).raise_for_status().json()
    assert (await access(api, guest))["role"] == "none"
    assert (await api.get("chats", headers=auth(guest))).json()["items"] == []
    grants = await api.get("invites/grants", headers=auth(admin), params={"account_id": uid})
    assert grants.raise_for_status().json()["items"] == [
        {
            "account_id": uid,
            "username": "alice",
            "enabled": True,
            "version": 3,
            "quota": 5,
            "used": 2,
            "reserved": 1,
            "available": 2,
            "active_count": 1,
        }
    ]
    path = f"invites/{key}"
    for url in (path + "/redemptions", "invites/audit", "invites/grants"):
        assert (await api.get(url, headers=auth(alice))).status_code == 403
    details = await api.get(path + "/redemptions", headers=auth(admin))
    assert {r["username"] for r in details.json()["items"]} == {"guest", "other_name"}
    history = await api.get("invites", headers=auth(alice), params={"status": "active"})
    assert [r["uses"] for r in history.json()["items"]] == [2]
    assert "other_name" not in history.text
    assert (await api.post(path + "/revoke", headers=auth(boris))).status_code == 403
    first = await api.post(path + "/revoke", headers=auth(alice))
    assert first.raise_for_status().json()["status"] == "revoked"
    assert first.json() == (await api.post(path + "/revoke", headers=auth(admin))).json()
    assert (await access(api, alice))["available"] == 3
    assert (await register(api, item["code"], "later")).json()["code"] == "invalid_invite"
    audit = await api.get("invites/audit", headers=auth(admin), params={"target_id": uid})
    logs = audit.raise_for_status().json()["items"]
    assert [r["action"] for r in logs].count("revoked") == 1
    assert logs[0]["actor_username"] == "alice" and logs[0]["target_username"] == "alice"
    for response in (audit, history, grants, details, first):
        assert all(
            value not in response.text
            for value in (item["code"], "code_hash", "other_login", "private_")
        )
    async with identity_engine.connect() as db:
        await db.execute(text("SELECT sc_verify_invites()"))


async def test_pause_rights_and_audit_scope(api, admin, users, cluster):
    alice, boris = users
    for user in users:
        assert (await change(api, admin, user)).status_code == 200
    assert (await policy(api, alice, False)).status_code == 403
    assert (await change(api, alice, boris)).status_code == 403
    assert (await change(api, admin, admin)).status_code == 422
    first = (await issue(api, alice, 3)).raise_for_status().json()
    other = (await issue(api, alice)).raise_for_status().json()
    assert (
        await api.post(f"invites/{first['invite_id']}/revoke", headers=auth(boris))
    ).status_code == 404
    assert (await api.get("invites", headers=auth(boris))).json()["items"] == []
    uid = alice["profile"]["account_id"]
    assert (
        await api.get("invites", headers=auth(boris), params={"issuer_id": uid})
    ).status_code == 404
    assert (await policy(api, admin, False)).raise_for_status().json()["policy_version"] == 2
    assert (await policy(api, admin, True)).json()["code"] == "invite_conflict"
    for user in (admin, alice):
        assert (await issue(api, user)).json()["code"] == "invite_issuance_paused"
    async with cluster.database("identity")() as db:
        service = Services(db, cluster.config("identity")).accounts
        with pytest.raises(AppError, match="invite_issuance_paused"):
            await service.demo_invites(PASSWORD)
    guest = (await register(api, first["code"], "guest")).raise_for_status().json()
    assert (await policy(api, admin, True, 2)).status_code == 200
    closed = (await change(api, admin, alice, 5, 1, False)).raise_for_status().json()
    assert closed["used"] == 1 and closed["reserved"] == 0 and closed["active_count"] == 0
    assert (await access(api, alice))["role"] == "none"
    assert (await api.get("invites", headers=auth(alice))).status_code == 403
    assert (await issue(api, alice)).status_code == 403
    assert (await change(api, admin, alice, 0, 2)).json()["code"] == "invite_quota_too_low"
    assert (await change(api, admin, alice, 5, 2)).raise_for_status().json()["available"] == 4
    for item in (first, other):
        assert (await register(api, item["code"], "late")).json() == {"code": "invalid_invite"}
    assert (await api.get("me", headers=auth(guest))).status_code == 200
    assert (await issue(api, alice, 4)).status_code == 201
    logs = await api.get(
        "invites/audit", params={"target_id": uid, "action": "revoked"}, headers=auth(admin)
    )
    assert {r["invite_id"] for r in logs.json()["items"]} == {
        first["invite_id"],
        other["invite_id"],
    }
    for path in ("invites", "invites/audit", "invites/grants"):
        first_page = (
            (await api.get(path, headers=auth(admin), params={"limit": 1}))
            .raise_for_status()
            .json()
        )
        cursor = first_page["next_cursor"]
        assert cursor
        second = (
            (await api.get(path, headers=auth(admin), params={"limit": 1, "cursor": cursor}))
            .raise_for_status()
            .json()
        )
        assert len(second["items"]) == 1 and first_page["items"] != second["items"]
        assert (
            await api.get(path, headers=auth(admin), params={"cursor": "invalid"})
        ).status_code == 422


async def test_same_request_races_once_per_issuer_and_cursor_never_widens_scope(api, admin, users):
    alice, boris = users
    for delegate in users:
        (await change(api, admin, delegate)).raise_for_status()
    request_id = str(uuid4())
    responses = await asyncio.gather(
        issue(api, alice, 2, request_id=request_id),
        issue(api, alice, 2, request_id=request_id),
    )
    assert sorted(response.status_code for response in responses) == [201, 409]
    denied = next(response for response in responses if response.status_code == 409)
    assert denied.json() == {"code": "invite_request_repeated"}
    assert (await access(api, alice))["reserved"] == 2
    (await issue(api, boris, 1, request_id=request_id)).raise_for_status()
    (await issue(api, alice)).raise_for_status()
    page = await api.get("invites", headers=auth(admin), params={"limit": 1})
    cursor = page.raise_for_status().json()["next_cursor"]
    assert cursor
    records = await api.get("invites", headers=auth(alice), params={"cursor": cursor})
    rows = records.raise_for_status().json()["items"]
    assert len(rows) == 1 and rows[0]["issuer_id"] == alice["profile"]["account_id"]
    assert rows[0]["max_uses"] == 2


async def test_two_issuers_requests_cannot_overreserve_and_expire_on_boundary(
    api, admin, users, cluster
):
    alice, _ = users
    assert (await change(api, admin, alice)).status_code == 200
    pair = await asyncio.gather(issue(api, alice, 3), issue(api, alice, 3))
    assert sorted(x.status_code for x in pair) == [201, 409]
    assert next(x.json()["code"] for x in pair if not x.is_success) == "invite_quota_exceeded"
    issued = next(x.json() for x in pair if x.is_success)
    end = datetime.fromisoformat(issued["expires_at"])
    uid = UUID(alice["profile"]["account_id"])

    class Clock:
        value = end - timedelta(seconds=1)

        def now(self):
            return self.value

    async with cluster.database("identity")() as db:
        service = Services(db, cluster.config("identity")).accounts
        clock = Clock()
        service.clock = clock
        before = await service.invites.access(uid)
        assert before.reserved == 3 and before.available == 2 and before.next_expiry == end
        clock.value = end
        after = await service.invites.access(uid)
        assert after.available == 5 and after.reserved == 0 and after.next_expiry is None
        expired = await service.invites.history(uid, "expired", None, None, None, 30)
        assert str(expired.items[0].invite_id) == issued["invite_id"]
        with pytest.raises(AppError, match="invalid_invite"):
            await service.register(issued["code"], "guest", PASSWORD, "guest", "Guest")
        await service.issue_invite(uid, 5)


async def test_failed_audit_rolls_back_invite_and_reservation(api, admin, users, monkeypatch):
    alice, _ = users
    await change(api, admin, alice)
    original = SqlAccountStore.audit_invite

    async def fail(*args, **kwargs):
        await original(*args, **kwargs)
        raise AppError("injected", 503)

    with monkeypatch.context() as patch:
        patch.setattr(SqlAccountStore, "audit_invite", fail)
        assert (await issue(api, alice, 5)).status_code == 503
    assert (await access(api, alice))["available"] == 5
    assert (await api.get("invites", headers=auth(alice))).json()["items"] == []
    request = str(uuid4())
    pair = await asyncio.gather(*(issue(api, alice, 5, request_id=request) for _ in range(2)))
    assert sorted(r.status_code for r in pair) == [201, 409]
    assert next(r.json()["code"] for r in pair if not r.is_success) == "invite_request_repeated"
    assert (await access(api, alice))["reserved"] == 5


async def test_racing_issue_against_quota_and_pause(api, admin, users):
    alice, boris = users
    for user in users:
        (await change(api, admin, user)).raise_for_status()
    create, shrink = await asyncio.gather(issue(api, alice, 4), change(api, admin, alice, 2, 1))
    if create.is_success:
        assert shrink.json() == {"code": "invite_quota_too_low"}
    else:
        assert create.json() == {"code": "invite_quota_exceeded"}
        assert shrink.raise_for_status().json()["available"] == 2
    create, pause = await asyncio.gather(issue(api, boris, 4), policy(api, admin, False))
    assert pause.raise_for_status().json()["issuance_enabled"] is False
    if create.is_success:
        assert (await register(api, create.json()["code"], "joined")).status_code == 201
    else:
        assert create.json() == {"code": "invite_issuance_paused"}
    assert (await issue(api, boris)).json() == {"code": "invite_issuance_paused"}


@pytest.mark.parametrize("revoke_grant", [False, True])
async def test_registration_races_revoke_in_both_lock_orders(
    api, admin, users, monkeypatch, revoke_grant
):
    alice, _ = users
    old_lock = SqlAccountStore.admin
    uid = UUID(alice["profile"]["account_id"])

    async def race(registration_first, version):
        grant = (await change(api, admin, alice, 5, version)).raise_for_status().json()
        issued = (await issue(api, alice, 2)).raise_for_status().json()
        # Stop one transaction while it owns the issuer lock, then start the other.
        first_locked, second_waiting = asyncio.Event(), asyncio.Event()

        async def hold(self, account_id, *, lock=False):
            if account_id != uid or not lock:
                return await old_lock(self, account_id, lock=lock)
            if first_locked.is_set():
                second_waiting.set()
                return await old_lock(self, account_id, lock=True)
            result = await old_lock(self, account_id, lock=True)
            first_locked.set()
            await second_waiting.wait()
            return result

        async def revoke():
            if revoke_grant:
                return await change(api, admin, alice, 5, grant["version"], False)
            return await api.post(f"invites/{issued['invite_id']}/revoke", headers=auth(admin))

        async def signup():
            return await register(api, issued["code"], "first" if registration_first else "last")

        async with asyncio.timeout(15):
            with monkeypatch.context() as patch:
                patch.setattr(SqlAccountStore, "admin", hold)
                first = asyncio.create_task(signup() if registration_first else revoke())
                await first_locked.wait()
                other = await (revoke() if registration_first else signup())
                first_response = await first
        signup_result, closed = (
            (first_response, other) if registration_first else (other, first_response)
        )
        assert signup_result.status_code == (201 if registration_first else 400)
        assert closed.status_code == 200
        if not registration_first:
            assert signup_result.json() == {"code": "invalid_invite"}
        current = (await api.get("invites/grants", headers=auth(admin))).json()["items"][0]
        assert current["reserved"] == 0 and current["used"] == 1
        return closed.json()["version"] if revoke_grant else grant["version"]

    version = await race(True, 0)
    await race(False, version)

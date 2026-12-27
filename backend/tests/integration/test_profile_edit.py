"""Identity owns the public name throughout registration, editing and reuse."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from simplechat.bootstrap.services import Services
from simplechat.identity.application.ports.inbound import UsernameCooldown
from simplechat.identity.infrastructure.persistence.repositories import SqlAccountStore
from simplechat.shared.errors import AppError
from tests.integration import test_api
from tests.integration.test_api import PASSWORD, auth, invite, register
from tests.integration.web_push import browser

pytestmark = pytest.mark.integration
api, users, admin = test_api.api, test_api.users, test_api.admin
ME = "me/profile"


@pytest.fixture(autouse=True)
def editor(monkeypatch):
    monkeypatch.setenv("SIMPLECHAT_PROFILE_EDIT", "1")
    monkeypatch.setenv("SIMPLECHAT_USERNAME_CHANGE", "1")
    monkeypatch.delenv("SIMPLECHAT_PROFILE_EDIT_ACCOUNTS", raising=False)


async def patch(api, user, version=1, **fields):
    return await api.patch(ME, headers=auth(user), json={"expected_version": version, **fields})


async def mine(api, user):
    return (await api.get(ME, headers=auth(user))).raise_for_status().json()


def uid(user):
    return UUID(user["profile"]["account_id"])


async def test_profile_contract_privacy_and_unicode(api, users):
    alice, bob = users
    own = await mine(api, alice)
    assert own == alice["profile"] | {
        "bio": None,
        "profile_version": 1,
        "can_edit_profile": True,
        "can_change_username": True,
        "username_change_available_at": None,
    }
    assert (await api.get(ME)).status_code == 401
    public = f"profiles/{uid(alice)}"
    assert (await api.get(public)).status_code == 401
    missing = await api.get(f"profiles/{uuid4()}", headers=auth(bob))
    assert missing.status_code == 404 and missing.json() == {"code": "profile_not_found"}
    about = "🚀" * 158 + "\nЯ"
    updated = (await patch(api, alice, display_name="  Мария ", bio="🚀" * 158 + "\r\nЯ  ")).json()
    assert updated == own | {"bio": about, "display_name": "Мария", "profile_version": 2}
    assert (await patch(api, bob, display_name="Мария")).status_code == 200
    expected = alice["profile"] | {"display_name": "Мария"}
    assert (await api.get(public, headers=auth(bob))).json() == expected | {"bio": about}
    assert (await api.get("me", headers=auth(alice))).json() == expected
    assert (await api.get("profiles/by-username/ALICE", headers=auth(bob))).json() == expected
    assert (
        await api.get("profiles/by-username/private_alice", headers=auth(bob))
    ).status_code == 404
    assert (await patch(api, alice, 2, bio=about)).json() == updated
    assert (await patch(api, alice, 2, display_name="  Мария")).json() == updated
    assert (await patch(api, alice, 2, bio="  ")).json() == updated | {
        "bio": None,
        "profile_version": 3,
    }
    assert (await patch(api, alice, 3, bio="hi")).status_code == 200
    assert (await patch(api, alice, 4, bio=None)).json()["bio"] is None


async def test_validation_no_mass_assignment_and_no_extra_events(api, admin, identity_engine):
    for fields in (
        {},
        {"display_name": ""},
        {"display_name": None},
        {"display_name": "☀" * 81},
        {"bio": "🐻" * 161},
        {"bio": False},
        {"bio": "\0"},
        {"username": None},
        {"username": "abc"},
        {"username": "a" * 33},
        {"username": "кириллица"},
        {"username": "@@alice"},
        {"username": "alice", "bio": None},
        {"username": "alice", "display_name": "Alice"},
        {"account_id": str(uuid4()), "bio": "about"},
        {"login": "secret", "bio": "about"},
        {"username_changed_at": None, "bio": "about"},
        {"expected_version": True, "bio": "about"},
        {"expected_version": 0, "bio": "about"},
        {"profile_version": 4, "bio": "about"},
    ):
        response = await patch(api, admin, **fields)
        assert response.status_code == 422, fields
        assert set(response.json()) == {"code"}
    assert (await api.patch(ME, headers=auth(admin), json={"bio": None})).status_code == 422
    assert (await mine(api, admin))["profile_version"] == 1
    async with identity_engine.connect() as db:
        assert await db.scalar(text("SELECT count(*) FROM username_history")) == 1
    response = await patch(api, admin, username="@Ab_0")
    assert response.json()["username"] == "ab_0"
    # A syntactically valid 32-character name reaches the cooldown check.
    response = await patch(api, admin, 2, username="a" * 32)
    assert response.json()["code"] == "username_cooldown"


async def test_flags_gate_mutation_not_name_reservations(api, users, admin, monkeypatch):
    alice, bob = users
    monkeypatch.delenv("SIMPLECHAT_PROFILE_EDIT")
    assert not (await mine(api, alice))["can_edit_profile"]
    assert (await patch(api, alice, display_name="Maria")).status_code == 403
    monkeypatch.setenv("SIMPLECHAT_PROFILE_EDIT", "1")
    monkeypatch.setenv("SIMPLECHAT_PROFILE_EDIT_ACCOUNTS", str(uid(alice)))
    monkeypatch.delenv("SIMPLECHAT_USERNAME_CHANGE")
    assert not (await mine(api, alice))["can_change_username"]
    assert (await patch(api, alice, username="different")).status_code == 403
    assert (await patch(api, alice, bio="about")).status_code == 200
    monkeypatch.setenv("SIMPLECHAT_USERNAME_CHANGE", "1")
    assert (await patch(api, alice, 2, username="@Different")).status_code == 200
    assert (await patch(api, bob, username="alice")).status_code == 403
    monkeypatch.setenv("SIMPLECHAT_PROFILE_EDIT_ACCOUNTS", "invalid")
    assert not (await mine(api, alice))["can_edit_profile"]
    monkeypatch.delenv("SIMPLECHAT_PROFILE_EDIT")
    code = await invite(api, admin)
    response = await api.post(
        "registrations",
        json={
            "code": code,
            "login": "another",
            "password": PASSWORD,
            "display_name": "Someone",
            "username": "Alice",
        },
    )
    assert response.status_code == 409 and response.json() == {"code": "username_taken"}
    assert (await register(api, code, "winner")).is_success


async def test_web_passive_read_origin_and_csrf(app, identity_engine):
    async with browser(app) as web:
        async with identity_engine.begin() as db:
            before = await db.scalar(
                text("""
                UPDATE sessions SET last_user_activity_at=now()-interval '3 hours'
                RETURNING last_user_activity_at
            """)
            )
        me = (await web.get(ME, headers={"X-User-Activity": "1"})).raise_for_status().json()
        await web.get("profiles/" + me["account_id"], headers={"X-User-Activity": "1"})
        async with identity_engine.connect() as db:
            assert await db.scalar(text("SELECT last_user_activity_at FROM sessions")) == before
        update = {"expected_version": 1, "bio": "about"}
        for headers in ({"Origin": "https://other.invalid"}, {"X-CSRF-Protection": "0"}):
            assert (await web.patch(ME, json=update, headers=headers)).status_code == 403
        assert (await web.patch(ME, json=update)).status_code == 200


async def test_concurrent_edits_version_and_owner(api, users):
    alice, bob = users
    replies = await asyncio.gather(
        patch(api, alice, username="maria"), patch(api, alice, username="marie")
    )
    winner, stale = sorted(replies, key=lambda reply: reply.status_code)
    assert winner.status_code == 200 and stale.status_code == 409
    assert stale.json() == {"code": "profile_conflict", "profile": winner.json()}
    assert (await mine(api, alice)) == winner.json()
    assert (
        await patch(api, alice, 2, username=winner.json()["username"].upper())
    ).json() == winner.json()
    early = await patch(api, alice, 2, username="alice")
    assert early.status_code == 409 and early.json() == {
        "code": "username_cooldown",
        "username_change_available_at": winner.json()["username_change_available_at"],
    }
    assert (await patch(api, alice, 2, bio="still editable")).json()["profile_version"] == 3
    for name in ("ALICE", winner.json()["username"]):
        occupied = await patch(api, bob, username=name)
        assert occupied.status_code == 409 and occupied.json() == {"code": "username_taken"}
    assert (await mine(api, bob))["profile_version"] == 1
    assert (await api.get("profiles/by-username/alice", headers=auth(bob))).status_code == 404
    login = await api.post("sessions", json={"login": "private_alice", "password": PASSWORD})
    assert login.raise_for_status().json()["profile"]["account_id"] == str(uid(alice))


async def test_two_accounts_claim_same_name(api, users, identity_engine):
    alice, bob = users
    replies = await asyncio.gather(
        patch(api, alice, username="@First"), patch(api, bob, username="FIRST")
    )
    assert sorted(response.status_code for response in replies) == [200, 409]
    for user, response in zip(users, replies, strict=True):
        state = await mine(api, user)
        if response.is_success:
            assert state["username"] == "first"
        else:
            assert response.json() == {"code": "username_taken"}
            assert state["username"] == user["profile"]["username"]
    async with identity_engine.connect() as db:
        await db.execute(text("SELECT sc_verify_usernames()"))


async def test_registration_races_rename(api, admin, users, identity_engine, monkeypatch):
    alice, _ = users
    code = await invite(api, admin)
    # Do not let the rename finish while registration is still hashing.
    contenders = asyncio.Barrier(2)
    lock_names = SqlAccountStore.lock_usernames

    async def race(store, first, second=None):
        if "winner" in {first, second}:
            await asyncio.wait_for(contenders.wait(), 5)
        await lock_names(store, first, second)

    monkeypatch.setattr(SqlAccountStore, "lock_usernames", race)
    edit, signup = await asyncio.gather(
        patch(api, alice, username="@Winner"), register(api, code, "winner")
    )
    assert edit.is_success != signup.is_success
    failed = signup if edit.is_success else edit
    assert failed.status_code == 409 and failed.json() == {"code": "username_taken"}
    if edit.is_success:
        assert (await register(api, code, "different")).is_success
    else:
        assert (await mine(api, alice))["profile_version"] == 1
    async with identity_engine.connect() as db:
        await db.execute(text("SELECT sc_verify_usernames()"))


@asynccontextmanager
async def accounts_at(cluster, at):
    class Clock:
        def now(self):
            return at

    async with cluster.database("identity")() as db:
        service = Services(db, cluster.config("identity")).accounts
        service.clock = Clock()
        yield service


async def rename_at(cluster, at, user, version, username):
    async with accounts_at(cluster, at) as service:
        return await service.edit_profile(
            uid(user), version, display_name=None, username=username, bio=None, set_bio=False
        )


async def test_return_and_release_restarts_reservation_and_cleanup_only_removes_old_periods(
    cluster, users
):
    alice, bob = users
    start = datetime.now(UTC)
    week, reserve = timedelta(days=7), timedelta(days=90)
    target = await rename_at(cluster, start, alice, 1, "other")
    assert target.username_change_available_at == start + week
    before = start + week - timedelta(seconds=1)
    with pytest.raises(UsernameCooldown) as early:
        await rename_at(cluster, before, alice, 2, "alice")
    assert early.value.available_at == start + week
    async with accounts_at(cluster, start + week) as service:
        assert (await service.own_profile(uid(alice))).username_change_available_at is None
    restored = await rename_at(cluster, start + week, alice, 2, "Alice")
    assert restored.username == "alice"
    assert restored.username_change_available_at == start + week * 2
    await rename_at(cluster, start + week * 2, alice, 3, "other")
    later = start + week * 2 + reserve
    database = cluster.database("identity")
    async with database.begin() as db:
        await SqlAccountStore(db).cleanup_usernames(start + week + reserve)
        assert (
            await db.scalar(
                text("SELECT count(*) FROM username_history WHERE ended_at IS NOT NULL")
            )
            == 1
        )
        assert (
            await db.scalar(text("SELECT available_at FROM username_claims WHERE username='alice'"))
            == later
        )
        await db.execute(text("SELECT sc_verify_usernames()"))
    with pytest.raises(AppError, match="username_taken"):
        await rename_at(cluster, later - timedelta(seconds=1), bob, 1, "alice")
    # Expired reservations must be available even without a cleanup pass.
    taken = await rename_at(cluster, later, bob, 1, "alice")
    assert taken.username == "alice"
    async with database.begin() as db:
        await SqlAccountStore(db).cleanup_usernames(later + reserve)
        await db.execute(text("SELECT sc_verify_usernames()"))
        assert (
            await db.scalar(
                text("SELECT count(*) FROM username_history WHERE ended_at IS NOT NULL")
            )
            == 0
        )
        assert (
            await db.scalar(
                text("SELECT count(*) FROM username_claims WHERE available_at IS NOT NULL")
            )
            == 0
        )
        assert await db.scalar(
            text("SELECT account_id FROM username_claims WHERE username='alice'")
        ) == uid(bob)


async def test_signup_at_exact_expiration_with_editor_off(cluster, users, admin, monkeypatch):
    start = datetime.now(UTC)
    await rename_at(cluster, start, users[0], 1, "other")
    monkeypatch.delenv("SIMPLECHAT_PROFILE_EDIT")
    release = start + timedelta(days=90)
    async with accounts_at(cluster, release - timedelta(seconds=1)) as service:
        invitation = await service.issue_invite(uid(admin))
        with pytest.raises(AppError, match="username_taken"):
            await service.register(invitation.code, "unused", PASSWORD, "alice", "Different")
    async with accounts_at(cluster, release) as service:
        winner = await service.register(invitation.code, "unused", PASSWORD, "ALICE", "Different")
        assert winner.account_id != uid(users[0])
        assert (await service.find_profile("alice")).account_id == winner.account_id


async def test_rollout_blocks_legacy_registration_while_reservation_is_active(
    cluster, users, identity_engine
):
    start = datetime.now(UTC)
    await rename_at(cluster, start, users[0], 1, "other")
    # The SQL issued by an old registration handler knows nothing about claims.
    async with identity_engine.begin() as db:
        uid_new = await db.scalar(
            text("""
            INSERT INTO accounts(id,login,created_at)
            VALUES(gen_random_uuid(),'oldclient',clock_timestamp()) RETURNING id
        """)
        )
        row = await db.scalar(
            text("""
            INSERT INTO profiles(account_id,username,display_name) VALUES (:id,'alice','Someone')
            ON CONFLICT (username) DO NOTHING RETURNING account_id
        """),
            {"id": uid_new},
        )
        assert row is None
        await db.execute(text("SELECT sc_verify_usernames()"))
        await db.rollback()


async def test_simultaneous_return_and_foreign_claim_at_exact_expiration(cluster, users):
    start = datetime.now(UTC)
    await rename_at(cluster, start, users[0], 1, "other")
    at = start + timedelta(days=90)
    outcomes = await asyncio.gather(
        rename_at(cluster, at, users[0], 2, "alice"),
        rename_at(cluster, at, users[1], 1, "ALICE"),
        return_exceptions=True,
    )
    errors = [exc for exc in outcomes if isinstance(exc, Exception)]
    assert len(errors) == 1
    assert isinstance(errors[0], AppError) and errors[0].code == "username_taken"
    async with cluster.database("identity").begin() as db:
        await SqlAccountStore(db).cleanup_usernames(at)
        await db.execute(text("SELECT sc_verify_usernames()"))
        active = await db.scalar(
            text("""
            SELECT account_id FROM username_claims WHERE username='alice' AND available_at IS NULL
        """)
        )
        assert active == uid(users[1] if isinstance(outcomes[0], Exception) else users[0])


async def test_single_profile_event_in_same_transaction_and_no_private_payload(cluster, users):
    alice, bob = users
    async with accounts_at(cluster, datetime.now(UTC)) as service:
        await service.edit_profile(
            uid(alice), 1, display_name="Изменено", username=None, bio="private bio", set_bio=True
        )
        await service.edit_profile(
            uid(alice), 2, display_name=None, username="@Alice", bio=None, set_bio=False
        )
        with pytest.raises(AppError, match="username_taken"):
            await service.edit_profile(
                uid(bob), 1, display_name=None, username="ALICE", bio=None, set_bio=False
            )
    async with cluster.database("identity")() as db:
        events = (
            await db.execute(
                text("""
            SELECT key,payload FROM service_outbox WHERE kind='profile.changed'
        """)
            )
        ).all()
    assert events == [
        (uid(alice), {"username": "alice", "display_name": "Изменено", "profile_version": 2})
    ]

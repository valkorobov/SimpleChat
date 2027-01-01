import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text

from simplechat.bootstrap import directory as chat
from simplechat.bootstrap import transport
from tests.integration import test_api, test_groups
from tests.integration.test_api import auth, invite, register

pytestmark = pytest.mark.integration
api, users, admin = test_api.api, test_api.users, test_api.admin


@pytest.fixture
def limited_lookups(monkeypatch):
    monkeypatch.setenv("SIMPLECHAT_ACCOUNT_LOOKUP_PER_MINUTE", "3")


async def test_profile_lookup_during_consumer_lag(limited_lookups, api, admin, cluster):
    alice = (await register(api, await invite(api, admin), "alice")).raise_for_status().json()
    async with cluster.engines["profile"].begin() as connection:
        assert await connection.scalar(text("SELECT count(*) FROM public_profiles")) == 0
    assert (await api.get("me", headers=auth(alice))).json() == alice["profile"]
    path = "profiles/by-username/"
    assert (await api.get(path + "@ALIce", headers=auth(admin))).json() == alice["profile"]
    assert (await api.get(path + "@bad", headers=auth(admin))).status_code == 422
    assert (await api.get(path + "private_alice", headers=auth(admin))).status_code == 404
    assert (await api.delete(f"sessions/{alice['session_id']}", headers=auth(alice))).is_success
    assert (await api.get("me", headers=auth(alice))).status_code == 401
    response = await api.get(path + "alice", headers=auth(admin))
    assert response.status_code == 429 and int(response.headers["Retry-After"]) > 0


async def test_username_ownership_and_sessions_do_not_depend_on_profile(app, api, admin):
    app.apps.pop("profile")
    code = await invite(api, admin, 2)

    async def create(login, username):
        return await api.post(
            "registrations",
            json={
                "login": login,
                "username": username,
                "display_name": "A",
                "code": code,
                "password": test_api.PASSWORD,
            },
        )

    attempts = await asyncio.gather(create("private_one", "alice"), create("private_two", "ALICE"))
    assert sorted(r.status_code for r in attempts) == [201, 409]
    assert next(r for r in attempts if not r.is_success).json()["code"] == "username_taken"
    assert (await create("private_three", "boris")).is_success
    login = (await api.post("sessions", json=test_api.ADMIN)).raise_for_status().json()
    payload = {"refresh_request_id": str(uuid4()), "refresh_token": login["refresh_token"]}
    rotated = (await api.post("sessions/refresh", json=payload)).raise_for_status().json()
    assert rotated["profile"] == admin["profile"]


async def test_lookup_and_me_cannot_use_even_an_exact_stale_hit(api, users, cluster):
    alice, bob = users
    async with cluster.engines["profile"].begin() as connection:
        # Seed a previous owner, stale display names, and a now-unassigned name.
        await connection.execute(
            text("""
                INSERT INTO public_profiles(account_id,username,display_name,profile_version)
                VALUES (:alice,'released','Stale',1),(:bob,'alice','Stale',1)
            """),
            {"alice": UUID(test_groups.account(alice)), "bob": UUID(test_groups.account(bob))},
        )
    assert (await api.get("me", headers=auth(alice))).json() == alice["profile"]
    path = "profiles/by-username/"
    assert (await api.get(path + "ALICE", headers=auth(bob))).json() == alice["profile"]
    missing = await api.get(path + "released", headers=auth(bob))
    assert missing.status_code == 404 and missing.json()["code"] == "profile_not_found"


async def test_member_suggestions_refresh_while_chat_consumer_is_offline(
    monkeypatch, api, app, users, cluster
):
    alice, bob = users
    group = await test_groups.group(api, alice)
    await test_groups.join(api, alice, group, bob)
    app.broker.consumers.pop(chat.GROUP)
    monkeypatch.setenv("SIMPLECHAT_PROFILE_EDIT", "1")
    monkeypatch.setenv("SIMPLECHAT_USERNAME_CHANGE", "1")
    renamed = await api.patch(
        "me/profile", headers=auth(alice), json={"expected_version": 1, "username": "alicia"}
    )
    renamed.raise_for_status()
    uid = UUID(test_groups.account(alice))
    database = cluster.database("chat")
    async with database() as session:
        assert (await session.get(chat.ChatProfile, uid)).username == "alice"
    members = await test_groups.items(api, bob, f"chats/{group['chat_id']}/members")
    assert next(m for m in members if m["account_id"] == str(uid))["username"] == "alicia"
    async with database() as session:
        assert (await session.get(chat.ChatProfile, uid)).profile_version == 2


async def test_members_rechecks_access_after_profile_refresh(monkeypatch, api, users):
    alice, bob = users
    group = await test_groups.group(api, alice)
    await test_groups.join(api, alice, group, bob)
    path = f"chats/{group['chat_id']}/members"
    refresh = chat.Directory.refresh_members

    async def remove_during_refresh(directory, ids):
        assert not directory.session.in_transaction()
        removed = await api.delete(
            f"{path}/{test_groups.account(bob)}", headers=test_groups.membership(alice, group)
        )
        removed.raise_for_status()
        await refresh(directory, ids)

    monkeypatch.setattr(chat.Directory, "refresh_members", remove_during_refresh)
    assert (await api.get(path, headers=auth(bob))).status_code == 404


async def test_profile_change_notifies_each_active_peer_once_without_chat_events(
    api, cluster, users
):
    alice, bob = users
    await test_api.open_direct(api, alice, bob)
    group = await test_groups.group(api, alice)
    await test_groups.join(api, alice, group, bob)
    database = cluster.database("chat")
    uid = UUID(test_groups.account(alice))
    peer = UUID(test_groups.account(bob))
    seqs = text("SELECT id,last_event_seq FROM chats ORDER BY id")
    async with database() as session:
        before = (await session.execute(seqs)).all()
    event = transport.Event(
        uuid4(),
        "identity.events.v1",
        uid,
        "profile.changed",
        {"username": "alicia", "display_name": "Alicia", "profile_version": 2},
        datetime.now(UTC),
    )
    await chat.receive(database, event)
    await chat.receive(database, event)
    await chat.receive(database, replace(event, event_id=uuid4()))
    stale = dict(event.payload, profile_version=1, username="alice")
    await chat.receive(database, replace(event, event_id=uuid4(), payload=stale))
    async with database() as session:
        assert (await session.execute(seqs)).all() == before
        assert (await session.get(chat.ChatProfile, uid)).username == "alicia"
        rows = (await session.scalars(select(transport.Outbox))).all()
        assert [(row.key, row.topic, row.kind, row.payload) for row in rows] == [
            (peer, "chat.events.v1", "user.changed", {})
        ]


async def test_chat_legacy_event_first_contact_and_rebuild_use_current_version(app, cluster, users):
    uid = UUID(test_groups.account(users[0]))
    database = cluster.database("chat")
    async with cluster.engines["identity"].begin() as db:
        await db.execute(text("UPDATE profiles SET display_name='Changed' WHERE username='alice'"))
    async with database.begin() as session:
        await session.execute(text("UPDATE chat_profiles SET profile_version=0"))
    async with database() as session:
        directory = chat.Directory(session)
        await directory.prepare({uid})
        async with session.begin():
            saved = await session.get(chat.ChatProfile, uid)
            assert (saved.profile_version, saved.display_name) == (2, "Changed")
    event = transport.Event(
        uuid4(),
        "identity.events.v1",
        uid,
        "profile.changed",
        {"username": "former", "display_name": "Stale"},
        datetime.now(UTC),
    )
    await chat.receive(database, event)
    async with database.begin() as session:
        assert await session.get(transport.Inbox, (chat.GROUP, event.event_id))
        assert (await session.get(chat.ChatProfile, uid)).username == "alice"
        await session.execute(text("DELETE FROM chat_profiles"))
    await chat.receive(database, event)
    async with database() as session:
        assert await session.get(chat.ChatProfile, uid) is None
    await chat.reconcile(database)
    await chat.reconcile(database)
    async with database() as session:
        saved = await session.get(chat.ChatProfile, uid)
        assert (saved.profile_version, saved.display_name) == (2, "Changed")

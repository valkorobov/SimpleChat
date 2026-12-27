import asyncio
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from simplechat.bootstrap import dead_letters, profile, transport
from simplechat.profile.application import Directory
from simplechat.profile.infrastructure.persistence import SqlProjection
from tests.integration import test_api
from tests.integration.test_api import auth, invite, register

pytestmark = pytest.mark.integration
api, users, admin = test_api.api, test_api.users, test_api.admin


@pytest.fixture
def limited_lookups(monkeypatch):
    monkeypatch.setenv("SIMPLECHAT_ACCOUNT_LOOKUP_PER_MINUTE", "3")


async def test_profile_lookup_during_consumer_lag(limited_lookups, app, api, admin, cluster):
    app.broker.consumers.pop(profile.GROUP)
    alice = (await register(api, await invite(api, admin), "alice")).raise_for_status().json()
    async with cluster.engines["profile"].begin() as connection:
        await connection.execute(text("DELETE FROM public_profiles WHERE username='alice'"))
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
    app.broker.consumers.pop(profile.GROUP)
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


async def test_profile_versions_inbox_rollback_and_rebuild(api, cluster, users):
    alice = users[0]
    uid = UUID(alice["profile"]["account_id"])
    database = cluster.database("profile")
    projection = SqlProjection(database)
    assert (await projection.cached(uid)).profile_version == 1
    async with cluster.engines["identity"].begin() as db:
        await db.execute(text("UPDATE profiles SET display_name='New' WHERE username='alice'"))
    await api.get("me", headers=auth(alice))
    updated = await projection.cached(uid)
    assert updated.profile_version == 2 and updated.display_name == "New"

    def change(version):
        return transport.Event(
            uuid4(),
            "identity.events.v1",
            uid,
            "profile.changed",
            {"username": "alice", "display_name": "Older", "profile_version": version},
            datetime.now(UTC),
        )

    rejected = change(0)
    with pytest.raises(dead_letters.InvalidRecord):
        await profile.receive(database, rejected)
    async with database() as session:
        assert await session.get(transport.Inbox, (profile.GROUP, rejected.event_id)) is None
    older = change(1)
    await profile.receive(database, older)
    await profile.receive(database, change(2))
    assert await projection.cached(uid) == updated
    async with database.begin() as session:
        await session.execute(text("DELETE FROM public_profiles"))
    await profile.receive(database, older)
    assert await projection.cached(uid) is None
    directory = Directory(profile.Identity(), projection)
    await directory.reconcile()
    await directory.reconcile()
    assert await projection.cached(uid) == updated

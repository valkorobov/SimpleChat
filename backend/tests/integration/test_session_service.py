"""Verify the combined Inbox RPC on Python and, with SIMPLECHAT_TEST_SESSION_GO, Go."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text

from simplechat.bootstrap import directory
from tests.integration import test_api
from tests.integration.go_service import session_service
from tests.integration.test_api import auth

pytestmark = pytest.mark.integration
api = test_api.api
admin = test_api.admin
users = test_api.users
alice_other_device = test_api.alice_other_device


@pytest.fixture(autouse=True)
def combined(monkeypatch):
    monkeypatch.setenv("SIMPLECHAT_TEST_INBOX_COMBINED", "1")
    monkeypatch.setenv("SIMPLECHAT_SESSION_STATS", "1")


@pytest.fixture
async def rpc(app):
    owner = os.environ["SIMPLECHAT_SESSION_OWNER"]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app.apps[owner]), base_url="http://test"
    ) as client:
        yield client


def key(name="SESSION_INBOX_RPC_KEY"):
    return {"X-Internal-Token": os.environ["SIMPLECHAT_" + name]}


def payload(user):
    return {
        "access_token": user["access_token"],
        "client": "ios",
        "activity": False,
        "expected_id": user["session_id"],
        "ip": "192.0.2.3",
    }


async def test_combined_contract_and_scope(rpc, users, alice_other_device):
    alice, bob = users
    path = "/internal/resolve-inbox"
    for caller in ("INTERNAL_TOKEN", "SESSION_CHAT_RPC_KEY", "CHAT_WRITE_IDENTITY_RPC_KEY"):
        denied = await rpc.post(path, headers=key(caller), json=payload(alice))
        assert denied.status_code == 403
    swapped = {**payload(alice), "account_id": bob["profile"]["account_id"]}
    assert (await rpc.post(path, headers=key(), json=swapped)).status_code == 422
    for wrong in ({"expected_id": bob["session_id"]}, {"client": "web"}, {"access_token": "x"}):
        response = await rpc.post(path, headers=key(), json={**payload(alice), **wrong})
        assert response.status_code == 401 and response.json() == {"code": "invalid_session"}

    for user in (alice, bob, alice_other_device):
        # Compare UUIDs and timestamps as typed values. The equivalent Go
        # timestamp may omit trailing fractional zeros in RFC3339.
        original = await directory.RemoteSessions("identity").resolve(
            user["access_token"], "ios", expected_id=UUID(user["session_id"])
        )
        preview = await directory.RemoteSecurity().preview(original.account_id)
        assert (preview is None) == (user is bob)
        response = await rpc.post(path, headers=key(), json=payload(user))
        wire = response.raise_for_status().json()
        assert set(wire) == {"session", "preview"}
        assert wire["session"]["device"] == {
            "device_name": "Unknown",
            "os": None,
            "version": None,
            "ip": None,
            "region": None,
        }
        assert directory.SessionPreview.model_validate(wire) == directory.SessionPreview(
            session=original, preview=preview
        )


async def test_combined_activation_and_counters(rpc, admin, identity_engine):
    sid = UUID(admin["session_id"])
    previous = datetime.now(UTC) - timedelta(minutes=5)
    async with identity_engine.begin() as conn:
        await conn.execute(
            text("UPDATE sessions SET last_user_activity_at=:at,region='Private' WHERE id=:sid"),
            {"sid": sid, "at": previous},
        )

    async def resolve(active):
        response = await rpc.post(
            "/internal/resolve-inbox", headers=key(), json={**payload(admin), "activity": active}
        )
        return directory.SessionPreview.model_validate(response.raise_for_status().json()).session

    assert (await resolve(False)).last_user_activity_at == previous
    assert (await resolve(True)).last_user_activity_at == previous
    after = await resolve(True)
    assert after.last_user_activity_at > previous
    async with identity_engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT last_user_activity_at,ip,region FROM sessions WHERE id=:sid"),
                {"sid": sid},
            )
        ).one()
        assert tuple(row) == (after.last_user_activity_at, "192.0.2.3", None)
    stats = (
        (await rpc.get("/internal/stats", headers=key("INTERNAL_TOKEN"))).raise_for_status().json()
    )
    assert stats["resolve_inbox"] == 3 and stats["updated"] == 1


async def test_concurrent_lists_do_not_share_preview_or_repeat_authentication(
    app, api, users, alice_other_device, monkeypatch
):
    alice, bob = users
    original = app.inbox_rpc.post
    calls = []

    async def observe(owner, path, body):
        if owner in ("session", "identity"):
            calls.append((owner, path))
        value = await original(owner, path, body)
        await asyncio.sleep(0)
        return value

    monkeypatch.setattr(app.inbox_rpc, "post", observe)
    clients = [alice, bob, alice_other_device, bob]
    pages = await asyncio.gather(*(api.get("chats", headers=auth(user)) for user in clients))
    systems = [page.raise_for_status().json()["system"] for page in pages]
    assert systems[0] and systems[0] == systems[2]
    assert systems[1] is systems[3] is None
    assert calls == [(os.environ["SIMPLECHAT_SESSION_OWNER"], "/internal/resolve-inbox")] * 4


async def test_refresh_and_revocation_visible_to_next_combined_request(api, admin):
    active = {**auth(admin), "X-User-Activity": "1"}
    refresh = {"refresh_request_id": str(uuid4()), "refresh_token": admin["refresh_token"]}
    page, rotated = await asyncio.gather(
        api.get("chats", headers=active),
        api.post("sessions/refresh", json=refresh),
    )
    assert page.status_code in {200, 401}
    current = auth(rotated.raise_for_status().json())
    assert (await api.get("chats", headers=active)).status_code == 401
    assert (await api.get("chats", headers=current)).status_code == 200
    logout = await api.delete(f"sessions/{admin['session_id']}", headers=current)
    assert logout.status_code == 204
    assert (await api.get("chats", headers=current)).status_code == 401


async def test_preview_failure_preserves_activity_and_aborts_list(
    app, api, admin, identity_engine, monkeypatch
):
    sid = UUID(admin["session_id"])
    previous = datetime.now(UTC) - timedelta(minutes=5)
    # Keep the session table available. Make the subsequent preview query
    # fail in the same way for both implementations on this disposable DB.
    async with identity_engine.begin() as conn:
        await conn.execute(
            text("UPDATE sessions SET last_user_activity_at=:at WHERE id=:sid"),
            {"sid": sid, "at": previous},
        )
        await conn.exec_driver_sql("ALTER TABLE security_preferences RENAME TO unavailable_prefs")
    try:
        called = []
        post = app.inbox_rpc.post

        async def observe(owner, path, request):
            called.append(path)
            return await post(owner, path, request)

        monkeypatch.setattr(app.inbox_rpc, "post", observe)
        response = await api.get("chats", headers=auth(admin) | {"X-User-Activity": "1"})
        assert response.status_code == 503
        assert called == ["/internal/resolve-inbox"]
    finally:
        async with identity_engine.begin() as conn:
            await conn.exec_driver_sql(
                "ALTER TABLE unavailable_prefs RENAME TO security_preferences"
            )
    async with identity_engine.connect() as conn:
        assert (
            await conn.scalar(
                text("SELECT last_user_activity_at FROM sessions WHERE id=:sid"), {"sid": sid}
            )
            > previous
        )
    assert (await api.get("chats", headers=auth(admin))).status_code == 200


async def test_session_refuses_extra_column_access(app, identity_engine):
    # The first process successfully used just the permitted columns. A
    # second process must refuse this DB if it can read users' IP addresses.
    async with identity_engine.begin() as conn:
        await conn.exec_driver_sql("GRANT SELECT (ip) ON sessions TO sc_session")
    with pytest.raises(RuntimeError, match="session exited during startup"):
        async with session_service(app.cluster.go_session_url):
            pytest.fail("Session accepted a forbidden column grant")


async def test_active_batch_belongs_to_go_session(app, users, alice_other_device, identity_engine):
    """Only Session may validate active generations. This check is read-only."""
    path = "/internal/realtime/active"
    rt = key("SESSION_REALTIME_RPC_KEY")
    common = key("INTERNAL_TOKEN")
    alice, bob = users
    first, second, third = (u["session_id"] for u in (alice, bob, alice_other_device))
    ids = [first, second, first, str(uuid4()), third]
    reference = datetime.now(UTC).replace(microsecond=0)

    async def snapshot():
        async with identity_engine.connect() as conn:
            return await conn.scalar(
                text("SELECT json_agg(row_to_json(s) ORDER BY s.id)::text FROM sessions s")
            )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app.apps["identity"]), base_url="http://test"
    ) as identity:
        assert (await identity.post(path, headers=common, json={"ids": ids})).status_code == 404

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app.apps["session"]), base_url="http://test"
    ) as rpc:

        async def active(identifiers):
            response = await rpc.post(path, headers=rt, json={"ids": identifiers})
            rows = response.raise_for_status().json()
            assert len({row[1] for row in rows}) == len(rows)
            return {row[1]: (row[0], row[2]) for row in rows}

        for invalid in ({}, {"ids": None}, {"ids": [None]}, {"ids": [first, "not-a-uuid"]}):
            assert (await rpc.post(path, headers=rt, json=invalid)).status_code == 422
        for headers in ({}, common, key()):
            assert (await rpc.post(path, headers=headers, json={"ids": ids})).status_code == 403
        assert (
            await rpc.post("/internal/resolve", headers=rt, json=payload(alice))
        ).status_code == 403
        before = await snapshot()
        assert await active([]) == {}
        live = await active(ids)
        assert sorted(live) == sorted({first, second, third})
        assert live[first][0] == live[third][0] == alice["profile"]["account_id"]
        assert before == await snapshot()
        async with identity_engine.begin() as conn:
            await conn.execute(
                text("UPDATE sessions SET access_expires_at=:at WHERE id=:sid"),
                {"at": reference, "sid": UUID(first)},
            )
            await conn.execute(
                text("UPDATE sessions SET last_user_activity_at=:at WHERE id=:sid"),
                {"at": reference - timedelta(days=90), "sid": UUID(second)},
            )
            await conn.execute(
                text("UPDATE sessions SET generation=generation+1 WHERE id=:sid"),
                {"sid": UUID(third)},
            )
        assert await active(ids) == {third: (live[third][0], live[third][1] + 1)}
        async with identity_engine.begin() as conn:
            await conn.execute(
                text("UPDATE sessions SET revoked_at=:at WHERE id=:sid"),
                {"at": reference, "sid": UUID(third)},
            )
        assert await active(ids) == {}
        stats = (await rpc.get("/internal/stats")).raise_for_status().json()
        assert stats["active"] == 4 and stats["active_ids"] == 12
        assert stats["active_results"] == 4 and stats["active_failures"] == 0
        assert stats["active_rpc_us"] >= stats["active_pool_us"] > 0

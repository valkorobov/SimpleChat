"""Device management across browser cookies, native tokens and live connections."""

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from simplechat.identity.infrastructure.persistence.sessions import SqlSessionStore
from simplechat.shared.runtime import SystemClock
from tests.integration.test_api import ADMIN, PASSWORD, Session, auth, invite, register
from tests.socket_client import web_socket

pytestmark = pytest.mark.integration
ALICE = {"login": "private_alice", "password": PASSWORD}


async def test_upgrade_preserves_existing_session_and_original_deadline(
    legacy_engine: AsyncEngine, alembic_config: Config
) -> None:
    def upgrade(connection: Connection) -> None:
        alembic_config.attributes["connection"] = connection
        command.downgrade(alembic_config, "0002")
        account_id, sid = uuid4(), uuid4()
        created = SystemClock().now() - timedelta(days=3)
        connection.execute(
            text(
                "INSERT INTO accounts (id, login, password_hash, created_at) "
                "VALUES (:id, 'legacy_login', 'unused', :at)"
            ),
            {"id": account_id, "at": created},
        )
        connection.execute(
            text(
                "INSERT INTO sessions (id, account_id, client, created_at, last_user_activity_at, "
                "generation, access_hash, access_expires_at) "
                "VALUES (:sid, :owner, 'web', :at, now(), 3, :digest, now() + interval '30 minutes')"
            ),
            {"sid": sid, "owner": account_id, "at": created, "digest": bytes(32)},
        )
        command.upgrade(alembic_config, "head")
        result = connection.execute(
            text("SELECT * FROM sessions WHERE id = :id"), {"id": sid}
        ).one()
        assert result.restricted_until == created + timedelta(hours=24)
        assert result.generation == 3 and result.revoked_at is None
        assert result.device_name == "Браузер" and result.ip is None

    async with legacy_engine.begin() as conn:
        await conn.run_sync(upgrade)


@pytest.fixture
async def native(app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=app, client=("192.0.2.1", 443)),
        base_url="https://chat.test/v1/",
        headers={
            "X-SimpleChat-Client": "ios",
            "X-Device-Name": "iPhone 17",
            "X-Device-OS": "iOS 27",
            "X-App-Version": "1.0",
            "X-Forwarded-For": "203.0.113.1",
        },
    ) as api:
        yield api


@pytest.fixture
async def owner(native: AsyncClient) -> Session:
    admin = (await native.post("sessions", json=ADMIN)).raise_for_status().json()
    return (await register(native, await invite(native, admin), "alice")).raise_for_status().json()


async def test_web_login_privacy_rotation_and_remote_logout(
    app: FastAPI, native: AsyncClient, owner: Session, identity_engine: AsyncEngine
) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app, client=("2001:db8::1", 443)),
        base_url="https://chat.test/v1/",
        headers={
            "X-SimpleChat-Client": "web",
            "X-CSRF-Protection": "1",
            "Origin": "https://chat.test",
            "User-Agent": "Mozilla/5.0 (Macintosh) Chrome/141 Safari/537.36 Edg/141.1",
            "X-Device-Name": "ignored",
        },
    ) as web:
        login = (await web.post("sessions", json=ALICE)).raise_for_status().json()
        sid = login["session_id"]
        web.headers["X-Session-Id"] = sid
        page = (await web.get("sessions")).raise_for_status().json()
        current, previous = page["items"]
        assert current["is_current"] and current["session_id"] == sid
        assert current["device_name"] == "Edge" and current["version"] == "141.1"
        assert current["os"] == "macOS" and current["ip"] == "2001:db8::1"
        until = datetime.fromisoformat(current["restricted_until"])
        assert until == datetime.fromisoformat(current["created_at"]) + timedelta(hours=24)
        assert until > datetime.fromisoformat(page["server_time"])
        assert not previous["is_current"] and previous["restricted_until"] is None
        assert previous["ip"] is None and previous["region"] is None
        assert previous["device_name"] == "iPhone 17" and previous["os"] == "iOS 27"
        assert previous["version"] == "1.0"
        assert not {"access_hash", "generation", "account_id", "login"} & current.keys()

        native_page = await native.get("sessions", headers=auth(owner))
        phone, browser = native_page.raise_for_status().json()["items"]
        assert phone["ip"] == "192.0.2.1" and browser["ip"] == "2001:db8::1"
        assert phone["is_current"] and phone["restricted_until"] is None
        refreshed = await web.post("sessions/refresh", json={"refresh_request_id": str(uuid4())})
        assert refreshed.raise_for_status().json() == login
        assert (await web.get("sessions")).json()["items"][0] == current
        for target in ("others", owner["session_id"]):
            blocked = await web.delete(f"sessions/{target}")
            assert blocked.status_code == 403 and blocked.json()["code"] == "session_restricted"

        async with identity_engine.begin() as conn:
            await conn.execute(
                text("UPDATE sessions SET restricted_until = now() WHERE id = :id"),
                {"id": UUID(sid)},
            )
        response = await web.delete(f"sessions/{owner['session_id']}")
        assert response.status_code == 204 and "set-cookie" not in response.headers
        assert (await web.get("sessions/current")).is_success
        assert (await native.get("me", headers=auth(owner))).status_code == 401
        assert len((await web.get("sessions")).json()["items"]) == 1


async def test_revoke_others_invalidates_access_refresh_tickets_and_socket(
    app: FastAPI, native: AsyncClient, owner: Session
) -> None:
    other = (await native.post("sessions", json=ADMIN)).raise_for_status().json()
    foreign = await native.delete(f"sessions/{other['session_id']}", headers=auth(owner))
    assert foreign.status_code == 404 and foreign.json()["code"] == "session_not_found"
    targets = [
        (await native.post("sessions", json=ALICE)).raise_for_status().json() for _ in range(2)
    ]
    tickets = [
        (await native.post("sessions/ws-tickets", headers=auth(target))).json()["ticket"]
        for target in targets
    ]
    async with web_socket(app, tickets[0]) as events:
        assert json.loads((await events.get())["text"])["type"] == "ready"
        assert (await native.delete("sessions/others", headers=auth(owner))).status_code == 204
        close = await events.get()
        assert close["type"] == "websocket.close" and close["code"] == 1008
    async with web_socket(app, tickets[1]) as events:
        assert (await events.get())["code"] == 1008
    for target in targets:
        assert (await native.get("me", headers=auth(target))).status_code == 401
        refresh = await native.post(
            "sessions/refresh",
            json={"refresh_token": target["refresh_token"], "refresh_request_id": str(uuid4())},
        )
        assert refresh.status_code == 401
    assert (await native.delete("sessions/others", headers=auth(owner))).status_code == 204
    assert (await native.get("me", headers=auth(other))).is_success
    assert (await native.get("me", headers=auth(owner))).is_success


async def test_mutual_revocation_has_one_winner(
    native: AsyncClient, owner: Session, identity_engine: AsyncEngine
) -> None:
    second = (await native.post("sessions", json=ALICE)).raise_for_status().json()
    async with identity_engine.begin() as conn:
        await conn.execute(
            text("UPDATE sessions SET restricted_until = now() WHERE id = :id"),
            {"id": UUID(second["session_id"])},
        )
    async with asyncio.timeout(5):
        attempts = await asyncio.gather(
            native.delete("sessions/others", headers=auth(owner)),
            native.delete(f"sessions/{owner['session_id']}", headers=auth(second)),
        )
    assert sorted(result.status_code for result in attempts) == [204, 401]
    live = [(await native.get("me", headers=auth(actor))).is_success for actor in (owner, second)]
    assert sum(live) == 1


async def test_inactive_session_and_network_expire_together(
    native: AsyncClient, owner: Session, identity_engine: AsyncEngine
) -> None:
    target = (await native.post("sessions", json=ALICE)).raise_for_status().json()
    sid = UUID(target["session_id"])
    now = SystemClock().now()
    async with AsyncSession(identity_engine) as db, db.begin():
        await db.execute(
            text("UPDATE sessions SET last_user_activity_at=:at, region='Test' WHERE id=:id"),
            {"at": now - timedelta(days=90), "id": sid},
        )
        store = SqlSessionStore(db)
        await store.cleanup(now - timedelta(microseconds=1))
        before = await store.find(sid)
        assert before is not None and before.device.ip == "192.0.2.1"
        await store.cleanup(now)
        expired = await store.find(sid)
        assert expired is not None and expired.device.ip is None and expired.device.region is None
    response = await native.get("sessions", headers=auth(owner))
    assert [item["session_id"] for item in response.json()["items"]] == [owner["session_id"]]
    assert (await native.get("me", headers=auth(target))).status_code == 401


# Identity receives the synthetic ASGI peer directly. Go Inbox receives an
# actual loopback connection. Neither may trust the supplied X-Forwarded-For.
@pytest.mark.parametrize(
    ("route", "peer_ip"), [("security/events", "192.0.2.1"), ("chats", "127.0.0.1")]
)
async def test_only_explicit_activity_advances_last_seen(
    native: AsyncClient, owner: Session, identity_engine: AsyncEngine, route: str, peer_ip: str
) -> None:
    headers = auth(owner)
    previous = SystemClock().now() - timedelta(minutes=5)
    async with identity_engine.begin() as conn:
        await conn.execute(
            text("UPDATE sessions SET last_user_activity_at=:at, ip=NULL WHERE id=:sid"),
            {"at": previous, "sid": UUID(owner["session_id"])},
        )

    async def current() -> dict:
        result = await native.get("sessions", headers=headers)
        return result.raise_for_status().json()["items"][0]

    assert (await native.get("chats", headers=headers)).is_success
    assert (await native.get("security/events", headers=headers)).is_success
    assert (await native.post("sessions/ws-tickets", headers=headers)).is_success
    idle = await current()
    assert datetime.fromisoformat(idle["last_user_activity_at"]) == previous
    assert idle["ip"] is None

    active = {**headers, "X-User-Activity": "1"}
    assert (await native.get(route, headers=active)).is_success
    seen = await current()
    assert datetime.fromisoformat(seen["last_user_activity_at"]) > previous
    assert seen["ip"] == peer_ip
    assert (await native.get(route, headers=active)).is_success
    assert (await current())["last_user_activity_at"] == seen["last_user_activity_at"]

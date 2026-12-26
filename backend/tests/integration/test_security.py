"""Both security views share one private journal and one account-level read position."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from simplechat.identity.domain.security import RETENTION
from simplechat.identity.domain.sessions import DeviceInfo
from simplechat.identity.infrastructure.persistence.security import (
    SecurityEventRow,
    SqlSecurityStore,
)
from tests.integration.test_api import (
    PASSWORD,
    Session,
    auth,
    open_direct,
)
from tests.integration.test_api import admin as admin
from tests.integration.test_api import alice_other_device as alice_other_device
from tests.integration.test_api import api as api
from tests.integration.test_api import users as users
from tests.socket_client import web_socket

pytestmark = pytest.mark.integration
LOGIN = {"login": "private_alice", "password": PASSWORD}


async def events(api: AsyncClient, actor: Session, **params: Any) -> dict[str, Any]:
    response = await api.get("security/events", headers=auth(actor), params=params)
    return response.raise_for_status().json()


async def read(api: AsyncClient, actor: Session, event_id: int) -> Response:
    return await api.put("security/read", headers=auth(actor), json={"event_id": event_id})


async def test_private_events_and_restricted_network_details(
    api: AsyncClient, users: tuple[Session, Session], alice_other_device: Session
) -> None:
    alice, boris = users
    page = await events(api, alice)
    login, registration = page["items"]
    assert [login["kind"], registration["kind"]] == ["login", "registration"]
    assert login["session_id"] == alice_other_device["session_id"]
    assert page["unread_count"] == 1 and page["last_read_id"] == 0
    assert (await events(api, alice, important=True))["items"] == [login]
    for event in page["items"]:
        assert event["ip"] is None and event["region"] is None
        detail = f"security/events/{event['id']}"
        assert (await api.get(detail, headers=auth(boris))).status_code == 404
        assert (await read(api, boris, event["id"])).status_code == 404
        full = (await api.get(detail, headers=auth(alice))).raise_for_status().json()
        assert full["ip"] == "127.0.0.1"
        restricted = (await api.get(detail, headers=auth(alice_other_device))).json()
        assert restricted["ip"] == ("127.0.0.1" if event == login else None)
        assert PASSWORD not in str(full) and LOGIN["login"] not in str(full)
    assert (await read(api, alice, registration["id"])).status_code == 404
    assert (await read(api, alice, login["id"] + 100)).status_code == 404
    assert (await events(api, alice))["unread_count"] == 1
    assert (await events(api, boris))["unread_count"] == 0
    assert (
        await api.get("security/events", headers=auth(alice), params={"limit": 101})
    ).status_code == 422
    assert (await read(api, alice, 2**53)).status_code == 422
    assert (await api.post("security/events", headers=auth(alice), json=login)).status_code == 405
    assert (
        await api.delete(f"security/events/{login['id']}", headers=auth(alice))
    ).status_code == 405
    preview = {
        "kind": "system",
        "key": "security",
        "last_event": {key: login[key] for key in ("id", "kind", "created_at", "count")},
        "unread_count": 1,
    }
    assert (await api.get("chats", headers=auth(alice))).json() == {
        "items": [],
        "system": preview,
        "own_avatar_id": None,
        "capabilities": {"replies": True},
    }
    assert (await api.get("chats", headers=auth(boris))).json()["system"] is None
    direct = await open_direct(api, alice, boris)
    assert (await read(api, alice_other_device, login["id"])).status_code == 204
    assert (await api.get("chats", headers=auth(alice))).json() == {
        "items": [direct],
        "system": {**preview, "unread_count": 0},
        "own_avatar_id": None,
        "capabilities": {"replies": True},
    }


async def test_pagination_monotonic_read_and_revocation(
    api: AsyncClient, users: tuple[Session, Session], alice_other_device: Session
) -> None:
    alice, _ = users
    extra = (await api.post("sessions", json=LOGIN)).raise_for_status().json()
    path = f"sessions/{extra['session_id']}"
    assert (await api.delete(path, headers=auth(alice))).status_code == 204
    head = await events(api, alice, important=True, limit=2)
    latest, middle = head["items"]
    assert latest["kind"] == "session_revoked" and latest["session_id"] == extra["session_id"]
    assert head["next_before"] == middle["id"] and head["unread_count"] == 3
    tail = await events(api, alice_other_device, important=True, before=head["next_before"])
    [earliest] = tail["items"]
    assert tail["next_before"] is None and tail["unread_count"] == 3
    assert latest["id"] > middle["id"] > earliest["id"]
    replies = await asyncio.gather(
        read(api, alice_other_device, middle["id"]), read(api, alice, earliest["id"])
    )
    assert all(reply.status_code == 204 for reply in replies)
    for device in [alice, alice_other_device]:
        page = await events(api, device)
        assert page["last_read_id"] == middle["id"] and page["unread_count"] == 1
    assert (await read(api, alice, latest["id"])).status_code == 204
    assert (await read(api, alice_other_device, earliest["id"])).status_code == 204
    assert (await events(api, alice_other_device))["unread_count"] == 0
    logout = await api.delete(
        f"sessions/{alice_other_device['session_id']}", headers=auth(alice_other_device)
    )
    assert logout.status_code == 204
    assert (await events(api, alice))["items"][0]["kind"] == "logout"
    assert (await events(api, alice, important=True))["items"][0] == latest


async def test_failed_logins_are_grouped_without_erasing_history(
    api: AsyncClient, users: tuple[Session, Session]
) -> None:
    alice, _ = users
    bad = {**LOGIN, "password": "wrong-password"}
    unknown = await api.post("sessions", json={**bad, "login": "nonexistent_user"})
    assert unknown.status_code == 401
    for _ in range(4):
        failed = await api.post("sessions", json=bad)
        assert failed.status_code == 401 and failed.json() == unknown.json()
    assert (await events(api, alice, important=True))["items"] == []
    assert (await api.post("sessions", json=bad)).status_code == 401
    [alert] = (await events(api, alice, important=True))["items"]
    assert alert["count"] == 5 and alert["kind"] == "login_failed"
    assert (await read(api, alice, alert["id"])).status_code == 204
    assert (await api.post("sessions", json=bad)).status_code == 401
    page = await events(api, alice, important=True)
    [newest] = page["items"]
    assert newest["count"] == 6 and newest["id"] > alert["id"]
    assert page["unread_count"] == 1
    system = (await api.get("chats", headers=auth(alice))).json()["system"]
    assert system["last_event"]["count"] == 6 and system["unread_count"] == 1
    journal = await events(api, alice)
    assert [event["kind"] for event in journal["items"]] == ["login_failed"] * 6 + ["registration"]
    assert bad["password"] not in str(journal)
    assert (await read(api, alice, alert["id"])).status_code == 204
    assert (await events(api, alice))["unread_count"] == 1


async def test_refresh_reuse_alert_only_for_confirmed_replay(
    api: AsyncClient, users: tuple[Session, Session], alice_other_device: Session
) -> None:
    alice, _ = users
    request = {
        "refresh_token": alice_other_device["refresh_token"],
        "refresh_request_id": str(uuid4()),
    }
    for _ in range(2):
        assert (await api.post("sessions/refresh", json=request)).status_code == 200
    assert (await events(api, alice))["unread_count"] == 1
    request["refresh_request_id"] = str(uuid4())
    assert (await api.post("sessions/refresh", json=request)).status_code == 401
    alert, login = (await events(api, alice, important=True))["items"]
    assert alert["kind"] == "refresh_reuse"
    assert alert["session_id"] == login["session_id"] == alice_other_device["session_id"]
    assert request["refresh_token"] not in str(alert)


async def test_security_signals_contain_no_details_and_reach_both_devices(
    app: FastAPI, api: AsyncClient, users: tuple[Session, Session]
) -> None:
    alice, _ = users

    async def ticket(device: Session) -> str:
        response = await api.post("sessions/ws-tickets", headers=auth(device))
        return response.raise_for_status().json()["ticket"]

    change = {"v": 1, "type": "user.changed"}
    async with web_socket(app, await ticket(alice)) as primary:
        assert json.loads((await primary.get())["text"])["type"] == "ready"
        another = (await api.post("sessions", json=LOGIN)).raise_for_status().json()
        assert json.loads((await primary.get())["text"]) == change
        async with web_socket(app, await ticket(another)) as secondary:
            assert json.loads((await secondary.get())["text"])["type"] == "ready"
            [login] = (await events(api, another, important=True))["items"]
            assert (await read(api, another, login["id"])).status_code == 204
            for queue in [primary, secondary]:
                assert json.loads((await queue.get())["text"]) == change
            assert (await events(api, alice, important=True))["unread_count"] == 0


async def test_retention_before_and_after_bounded_cleanup(
    api: AsyncClient,
    users: tuple[Session, Session],
    alice_other_device: Session,
    identity_engine: AsyncEngine,
    engine: AsyncEngine,
) -> None:
    alice, _ = users
    login, registration = (await events(api, alice))["items"]
    now = datetime.now(UTC)
    async with identity_engine.begin() as conn:
        await conn.execute(
            update(SecurityEventRow)
            .where(SecurityEventRow.account_id == UUID(alice["profile"]["account_id"]))
            .values(created_at=now - RETENTION)
        )
    for important in (False, True):
        page = await events(api, alice, important=important)
        assert page["items"] == [] and page["unread_count"] == 0
    assert (await api.get("chats", headers=auth(alice))).json()["system"] is None
    assert (await read(api, alice, login["id"])).status_code == 404
    assert (await api.get(f"security/events/{login['id']}", headers=auth(alice))).status_code == 404
    async with AsyncSession(identity_engine) as session, session.begin():
        store = SqlSecurityStore(session)
        assert await store.cleanup(now - timedelta(microseconds=1)) == 0
        assert await store.cleanup(now, batch_size=1) == 1
        assert await store.cleanup(now) == 1
        assert await store.cleanup(now) == 0
        assert (
            await session.scalar(
                select(func.count()).where(
                    SecurityEventRow.id.in_([login["id"], registration["id"]])
                )
            )
            == 0
        )
    async with AsyncSession(engine) as chat:
        assert await chat.scalar(text("SELECT count(*) FROM messages")) == 0


async def test_event_rollback_and_failure_source_window(
    api: AsyncClient, users: tuple[Session, Session], identity_engine: AsyncEngine
) -> None:
    alice, _ = users
    owner = UUID(alice["profile"]["account_id"])
    now = datetime.now(UTC)
    device = DeviceInfo("iOS", None, None, "192.0.2.1")
    other = DeviceInfo("iOS", None, None, "192.0.2.2")
    async with AsyncSession(identity_engine) as session:
        store = SqlSecurityStore(session)
        async with session.begin():
            await store.append(owner, "login", now, uuid4(), device)
            await session.rollback()
        async with session.begin():
            await store.append(owner, "login_failed", now - timedelta(minutes=10), None, device)
            await store.append(owner, "login_failed", now, None, device)
            await store.append(owner, "login_failed", now, None, other)
            await store.append(owner, "login_failed", now, None, device)
    assert (await events(api, alice, important=True))["items"] == []

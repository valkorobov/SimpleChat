"""Acceptance tests for direct chats and synchronization. HTTP and WebSocket requests go to their owning services."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from simplechat.sync.infrastructure.persistence.journal import PostgresChangeJournal
from tests.socket_client import web_socket

pytestmark = pytest.mark.integration
PASSWORD = "password-for-test"
ADMIN = {"login": "private_admin", "password": PASSWORD}
Session = dict[str, Any]


@pytest.fixture
async def api(app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://chat.test/v1/",
        headers={"X-SimpleChat-Client": "ios"},
    ) as client:
        yield client


@pytest.fixture
async def admin(api: AsyncClient) -> Session:
    return (await api.post("sessions", json=ADMIN)).raise_for_status().json()


def auth(session: Session) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {session['access_token']}",
        "X-Session-Id": session["session_id"],
    }


async def invite(api: AsyncClient, issuer: Session, count: int = 1) -> str:
    response = await api.post("invites", headers=auth(issuer), json={"max_uses": count})
    return response.raise_for_status().json()["code"]


async def register(api: AsyncClient, code: str, username: str) -> Response:
    return await api.post(
        "registrations",
        json={
            "code": code,
            "login": f"private_{username}",
            "password": PASSWORD,
            "username": username,
            "display_name": username.title(),
        },
    )


@pytest.fixture
async def users(api: AsyncClient, admin: Session) -> tuple[Session, Session]:
    code = await invite(api, admin, 2)
    alice = (await register(api, code, "alice")).raise_for_status().json()
    boris = (await register(api, code, "boris")).raise_for_status().json()
    return alice, boris


async def open_direct(api: AsyncClient, actor: Session, peer: Session) -> dict[str, Any]:
    response = await api.post(
        "chats/direct", headers=auth(actor), json={"account_id": peer["profile"]["account_id"]}
    )
    return response.raise_for_status().json()


async def test_last_invitation_place_is_atomic(api: AsyncClient, admin: Session) -> None:
    code = await invite(api, admin)
    # Neither a private login conflict nor a name conflict consumes a seat.
    conflict = await register(api, code, "ADMIN")
    assert conflict.status_code == 409 and conflict.json()["code"] == "login_taken"
    response = await api.post(
        "registrations",
        json={
            "code": code,
            "login": "private_alice",
            "password": PASSWORD,
            "username": "AdMiN",
            "display_name": "Алиса",
        },
    )
    assert response.status_code == 409 and response.json()["code"] == "username_taken"
    replies = await asyncio.gather(register(api, code, "alice"), register(api, code, "boris"))
    assert sum(reply.is_success for reply in replies) == 1
    rejected = next(reply for reply in replies if not reply.is_success)
    assert rejected.status_code == 400 and rejected.json()["code"] == "invalid_invite"
    loser = "alice" if not replies[0].is_success else "boris"
    assert (await register(api, await invite(api, admin), loser)).is_success


async def test_concurrent_direct_open_and_private_profiles(
    api: AsyncClient, users: tuple[Session, Session], engine: AsyncEngine
) -> None:
    alice, boris = users
    profile = await api.get("profiles/by-username/@BoRis", headers=auth(alice))
    assert profile.json() == {
        "account_id": boris["profile"]["account_id"],
        "username": "boris",
        "display_name": "Boris",
    }
    assert (
        await api.get("profiles/by-username/private_boris", headers=auth(alice))
    ).status_code == 404
    assert (await api.post("invites", headers=auth(alice), json={})).status_code == 403
    left, right = await asyncio.gather(
        open_direct(api, alice, boris), open_direct(api, boris, alice)
    )
    assert left["chat_id"] == right["chat_id"]
    assert left["membership_id"] != right["membership_id"]
    async with engine.connect() as conn:
        assert await conn.scalar(text("SELECT count(*) FROM chats")) == 1
        assert await conn.scalar(text("SELECT count(*) FROM memberships")) == 2


async def test_lost_response_history_and_membership(
    api: AsyncClient, users: tuple[Session, Session], admin: Session, engine: AsyncEngine
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    assert (await api.get("chats", headers=auth(boris))).json()["items"] == []
    path = f"chats/{chat['chat_id']}/messages"
    headers = {**auth(alice), "X-Membership-Id": chat["membership_id"]}
    body = {"kind": "text", "text": "Первая\r\nстрока", "client_message_id": str(uuid4())}
    # The server committed the message, but the caller discards the acknowledgement.
    assert (await api.post(path, headers=headers, json=body)).status_code == 201
    replay = await api.post(path, headers=headers, json=body)
    assert replay.status_code == 200 and replay.json()["created_seq"] == "1"
    assert replay.json()["text"] == "Первая\nстрока"
    conflict = await api.post(path, headers=headers, json={**body, "text": "изменено"})
    assert conflict.status_code == 409 and conflict.json()["code"] == "idempotency_conflict"
    # Duplicate commands must still pass membership checks, even for an administrator.
    assert (await api.get(path, headers=auth(admin))).status_code == 404
    foreign = {**auth(admin), "X-Membership-Id": chat["membership_id"]}
    assert (await api.post(path, headers=foreign, json=body)).status_code == 404
    stale = {**auth(alice), "X-Membership-Id": str(uuid4())}
    denied = await api.post(path, headers=stale, json=body)
    assert denied.status_code == 409 and denied.json()["code"] == "stale_membership"
    second = {**body, "client_message_id": str(uuid4()), "text": "Второе"}
    responses = await asyncio.gather(
        *(api.post(path, headers=headers, json=second) for _ in range(2))
    )
    assert sorted(r.status_code for r in responses) == [200, 201]
    assert responses[0].json() == responses[1].json()
    [preview] = (await api.get("chats", headers=auth(boris))).json()["items"]
    assert preview["unread_count"] == 2 and preview["last_message"]["text"] == "Второе"
    page = (await api.get(path, headers=auth(boris), params={"limit": 1})).json()
    assert page["snapshot_seq"] == "2" and page["has_more"]
    assert page["membership_id"] == preview["membership_id"]
    [latest] = page["items"]
    assert latest["created_seq"] == "2" and "client_message_id" not in latest
    older = (
        await api.get(path, headers=auth(boris), params={"before": latest["created_seq"]})
    ).json()
    assert not older["has_more"]
    [first] = older["items"]
    assert first["message_id"] == replay.json()["message_id"]
    own = (await api.get(path, headers=auth(alice))).json()["items"]
    assert own == [replay.json(), responses[0].json()]
    async with engine.connect() as conn:
        assert await conn.scalar(text("SELECT count(*) FROM chat_events")) == 2


async def test_reused_submission_across_chats_leaves_no_sequence_gap(
    api: AsyncClient, users: tuple[Session, Session], admin: Session
) -> None:
    alice, boris = users
    first = await open_direct(api, alice, boris)
    second = await open_direct(api, alice, admin)
    body = {"kind": "text", "text": "Test", "client_message_id": str(uuid4())}

    async def send(chat: dict[str, Any], payload: dict[str, str]) -> Response:
        return await api.post(
            f"chats/{chat['chat_id']}/messages",
            json=payload,
            headers={**auth(alice), "X-Membership-Id": chat["membership_id"]},
        )

    left, right = await asyncio.gather(send(first, body), send(second, body))
    assert sorted([left.status_code, right.status_code]) == [201, 409]
    loser = second if left.is_success else first
    fresh = await send(loser, {**body, "client_message_id": str(uuid4())})
    assert fresh.status_code == 201 and fresh.json()["created_seq"] == "1"


@asynccontextmanager
async def fail_after_journal_insert(chat_admin: Any) -> AsyncIterator[None]:
    # Inject inside the Go process's transaction, after the journal insert.
    await chat_admin.execute("""
        CREATE FUNCTION force_rollback() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'forced rollback'; END $$;
        CREATE TRIGGER forced_failure AFTER INSERT ON chat_events
        FOR EACH ROW EXECUTE FUNCTION force_rollback()
    """)
    try:
        yield
    finally:
        await chat_admin.execute("DROP TRIGGER forced_failure ON chat_events")
        await chat_admin.execute("DROP FUNCTION force_rollback()")


async def test_rollback_after_journal_write(
    api: AsyncClient,
    users: tuple[Session, Session],
    chat_admin: Any,
    engine: AsyncEngine,
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    path = f"chats/{chat['chat_id']}/messages"
    headers = {**auth(alice), "X-Membership-Id": chat["membership_id"]}
    body = {"kind": "text", "text": "Текст", "client_message_id": str(uuid4())}
    async with fail_after_journal_insert(chat_admin):
        failed = await api.post(path, headers=headers, json=body)
        assert failed.status_code == 503 and failed.json() == {"code": "service_unavailable"}
    async with engine.connect() as conn:
        assert await conn.scalar(text("SELECT last_event_seq FROM chats")) == 0
        assert await conn.scalar(text("SELECT count(*) FROM messages")) == 0
        assert await conn.scalar(text("SELECT count(*) FROM chat_events")) == 0
    retry = await api.post(path, headers=headers, json=body)
    assert retry.status_code == 201 and retry.json()["created_seq"] == "1"


async def test_rotation_retry_replay_and_revocation(api: AsyncClient, admin: Session) -> None:
    other = (await api.post("sessions", json=ADMIN)).raise_for_status().json()
    payload = {"refresh_request_id": str(uuid4()), "refresh_token": admin["refresh_token"]}
    first, retry = await asyncio.gather(
        api.post("sessions/refresh", json=payload), api.post("sessions/refresh", json=payload)
    )
    rotated = first.raise_for_status().json()
    assert rotated == retry.raise_for_status().json()
    assert rotated["session_id"] == admin["session_id"]
    assert rotated["access_token"] != admin["access_token"]
    assert rotated["refresh_token"] != admin["refresh_token"]
    assert (await api.get("me", headers=auth(admin))).status_code == 401
    assert (await api.get("me", headers=auth(rotated))).is_success
    replay = await api.post(
        "sessions/refresh", json={**payload, "refresh_request_id": str(uuid4())}
    )
    assert replay.status_code == 401
    assert (await api.get("me", headers=auth(rotated))).status_code == 401
    assert (await api.get("me", headers=auth(other))).is_success
    logout = await api.delete(f"sessions/{other['session_id']}", headers=auth(other))
    assert logout.status_code == 204
    assert (await api.get("me", headers=auth(other))).status_code == 401


async def test_web_cookies_origin_csrf_and_session_binding(app: FastAPI) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://chat.test/v1/",
        headers={"X-SimpleChat-Client": "web", "Origin": "https://chat.test"},
    ) as web:
        assert (await web.post("sessions", json=ADMIN)).status_code == 403
        web.headers["X-CSRF-Protection"] = "1"
        rejected = await web.post("sessions", json=ADMIN, headers={"Origin": "https://other.test"})
        assert rejected.status_code == 403
        session = (await web.post("sessions", json=ADMIN)).raise_for_status()
        assert set(session.json()) == {"session_id", "profile"}
        cookies = session.headers.get_list("set-cookie")
        assert len(cookies) == 2
        for cookie in cookies:
            assert {"httponly", "secure", "samesite=lax"} <= set(cookie.lower().split("; "))
        assert (await web.get("sessions/current")).json() == session.json()
        web.headers["X-Session-Id"] = str(uuid4())
        assert (await web.get("me")).status_code == 401
        sid = session.json()["session_id"]
        web.headers["X-Session-Id"] = sid
        refresh = await web.post("sessions/refresh", json={"refresh_request_id": str(uuid4())})
        assert refresh.raise_for_status().json() == session.json()
        assert (await web.delete(f"sessions/{sid}")).status_code == 204
        assert not web.cookies
        assert (await web.get("sessions/current")).status_code == 401


async def test_ticket_and_committed_notification(
    app: FastAPI, api: AsyncClient, users: tuple[Session, Session], admin: Session
) -> None:
    alice, boris = users
    ticket = (await api.post("sessions/ws-tickets", headers=auth(boris))).json()["ticket"]
    async with web_socket(app, ticket) as events:
        assert json.loads((await events.get())["text"]) == {"type": "ready", "v": 1}
        async with web_socket(app, ticket) as duplicate:
            denial = await duplicate.get()
            assert denial["type"] == "websocket.close" and denial["code"] == 1008
        # SQL notifications are global. The recipient must not learn about an unrelated chat.
        other = await open_direct(api, alice, admin)
        outsider = await api.post(
            f"chats/{other['chat_id']}/messages",
            headers={**auth(alice), "X-Membership-Id": other["membership_id"]},
            json={"kind": "text", "text": "Private", "client_message_id": str(uuid4())},
        )
        assert outsider.status_code == 201
        chat = await open_direct(api, alice, boris)
        path = f"chats/{chat['chat_id']}/messages"
        sent = await api.post(
            path,
            headers={**auth(alice), "X-Membership-Id": chat["membership_id"]},
            json={"kind": "text", "text": "Привет!", "client_message_id": str(uuid4())},
        )
        assert sent.status_code == 201
        assert json.loads((await events.get())["text"]) == {
            "v": 1,
            "type": "chat.changed",
            "chat_id": chat["chat_id"],
            "last_event_seq": "1",
        }
        page = (await api.get(path, headers=auth(boris))).raise_for_status().json()
        assert page["items"][0]["message_id"] == sent.json()["message_id"]
        logout = await api.delete(f"sessions/{boris['session_id']}", headers=auth(boris))
        assert logout.status_code == 204
        close = await events.get()
        assert close["type"] == "websocket.close" and close["code"] == 1008


@pytest.fixture
async def alice_other_device(api: AsyncClient, users: tuple[Session, Session]) -> Session:
    alice, _ = users
    response = await api.post("sessions", json={"login": "private_alice", "password": PASSWORD})
    device = response.raise_for_status().json()
    assert device["profile"] == alice["profile"] and device["session_id"] != alice["session_id"]
    return device


async def send_for_read(api: AsyncClient, sender: Session, chat: dict[str, Any]) -> str:
    response = await api.post(
        f"chats/{chat['chat_id']}/messages",
        headers={**auth(sender), "X-Membership-Id": chat["membership_id"]},
        json={"kind": "text", "text": "Сообщение", "client_message_id": str(uuid4())},
    )
    assert response.status_code == 201
    return response.json()["created_seq"]


async def test_events_require_membership_and_a_canonical_cursor(
    api: AsyncClient, users: tuple[Session, Session], admin: Session
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    path = f"chats/{chat['chat_id']}/events"
    headers = auth(alice)
    assert (await api.get(path, params={"after": "0"})).status_code == 401
    for after in ("0", "1"):
        denied = await api.get(path, headers=auth(admin), params={"after": after})
        assert denied.status_code == 404

    assert (await api.get(path, headers=headers)).status_code == 422
    for after in ("", "00", "01", "-1", "+1", " 1", "1.0", "1e2", "١", str(2**63), "9" * 20):
        response = await api.get(path, headers=headers, params={"after": after})
        assert response.status_code == 422, after
    for limit in ("0", "-1", "201", "1.5"):
        response = await api.get(path, headers=headers, params={"after": "0", "limit": limit})
        assert response.status_code == 422, limit

    # A well-formed cursor beyond the watermark requires a new snapshot, not input correction.
    for after in ("1", str(2**63 - 1)):
        future = await api.get(path, headers=headers, params={"after": after})
        assert future.status_code == 410 and future.json() == {"code": "cursor_expired"}
    empty = await api.get(path, headers=headers, params={"after": "0", "limit": 200})
    assert empty.raise_for_status().json() == {
        "membership_id": chat["membership_id"],
        "events": [],
        "messages": [],
        "next_after": "0",
        "last_event_seq": "0",
        "has_more": False,
    }


async def test_event_pages_preserve_order_author_privacy_and_read_independence(
    api: AsyncClient, users: tuple[Session, Session]
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    peer = await open_direct(api, boris, alice)
    base = f"chats/{chat['chat_id']}"
    assert await send_for_read(api, alice, chat) == "1"
    assert await send_for_read(api, boris, peer) == "2"

    async def page(device: Session, after: str, limit: int) -> dict[str, Any]:
        response = await api.get(
            f"{base}/events", headers=auth(device), params={"after": after, "limit": limit}
        )
        return response.raise_for_status().json()

    first = await page(alice, "0", 1)
    assert first["next_after"] == "1" and first["last_event_seq"] == "2" and first["has_more"]
    # Another commit between pages must not shift the boundary or skip the second message.
    assert await send_for_read(api, alice, chat) == "3"
    second = await page(alice, first["next_after"], 2)
    assert second["next_after"] == second["last_event_seq"] == "3" and not second["has_more"]
    assert first["membership_id"] == second["membership_id"] == chat["membership_id"]
    history = await api.get(f"{base}/messages", headers=auth(alice))
    messages = history.raise_for_status().json()["items"]
    events = [
        {"seq": str(seq), "kind": "message.created", "entity_id": message["message_id"]}
        for seq, message in enumerate(messages, 1)
    ]
    assert first["events"] == events[:1] and second["events"] == events[1:]
    assert first["messages"] == messages[:1] and second["messages"] == messages[1:]
    assert ["client_message_id" in item for item in messages] == [True, False, True]

    other = await page(boris, "0", 200)
    assert other["membership_id"] == peer["membership_id"] and other["events"] == events
    assert ["client_message_id" in item for item in other["messages"]] == [False, True, False]
    assert [item["message_id"] for item in other["messages"]] == [e["entity_id"] for e in events]
    read = await api.put(
        f"{base}/read",
        headers=auth(boris),
        json={"membership_id": peer["membership_id"], "last_read_seq": "3"},
    )
    assert read.raise_for_status().json()["last_read_seq"] == "3"
    assert await page(boris, other["next_after"], 1) == {
        "membership_id": peer["membership_id"],
        "events": [],
        "messages": [],
        "next_after": "3",
        "last_event_seq": "3",
        "has_more": False,
    }


async def test_event_page_uses_one_snapshot_during_a_concurrent_send(
    api: AsyncClient, users: tuple[Session, Session], chat_admin: Any
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    peer = await open_direct(api, boris, alice)
    path = f"chats/{chat['chat_id']}/events"
    assert await send_for_read(api, alice, chat) == "1"
    # Hold the real writer after allocating the second sequence, then wait
    # until the reader has its snapshot and is blocked on the journal.
    await chat_admin.execute("""
        CREATE FUNCTION pause_writer() RETURNS trigger LANGUAGE plpgsql
        SECURITY DEFINER SET search_path=pg_catalog,public AS $$
        BEGIN
            LOCK TABLE chat_events IN ACCESS EXCLUSIVE MODE;
            PERFORM pg_advisory_xact_lock(927);
            RETURN NEW;
        END $$;
        CREATE TRIGGER pause_writer AFTER INSERT ON chat_events
        FOR EACH ROW EXECUTE FUNCTION pause_writer()
    """)
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        async with chat_admin.transaction():
            await chat_admin.execute("SELECT pg_advisory_xact_lock(927)")
            writer = tasks.create_task(send_for_read(api, boris, peer))
            while not await chat_admin.fetchval("""
                SELECT EXISTS(SELECT FROM pg_locks WHERE locktype='advisory'
                  AND NOT granted AND pg_backend_pid()=ANY(pg_blocking_pids(pid)))
            """):
                assert not writer.done()
                await asyncio.sleep(0.01)
            read = tasks.create_task(api.get(path, headers=auth(alice), params={"after": "0"}))
            while not await chat_admin.fetchval("""
                SELECT EXISTS(SELECT FROM pg_locks WHERE relation='chat_events'::regclass
                  AND mode='AccessShareLock' AND NOT granted)
            """):
                assert not read.done()
                await asyncio.sleep(0.01)
    assert writer.result() == "2"
    response = read.result()
    before = response.raise_for_status().json()
    assert before["next_after"] == before["last_event_seq"] == "1" and not before["has_more"]
    assert [event["seq"] for event in before["events"]] == ["1"]
    assert [item["created_seq"] for item in before["messages"]] == ["1"]
    response = await api.get(path, headers=auth(alice), params={"after": before["next_after"]})
    after = response.raise_for_status().json()
    assert after["next_after"] == after["last_event_seq"] == "2" and not after["has_more"]
    assert [event["seq"] for event in after["events"]] == ["2"]
    assert [item["created_seq"] for item in after["messages"]] == ["2"]


async def test_expired_cursor_keeps_messages_and_continues_at_retention_boundary(
    api: AsyncClient, users: tuple[Session, Session], engine: AsyncEngine
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    path = f"chats/{chat['chat_id']}"
    assert await send_for_read(api, alice, chat) == "1"
    assert await send_for_read(api, alice, chat) == "2"

    # Advance only the cleanup clock in this test's private database.
    async with AsyncSession(engine) as session, session.begin():
        removed = await PostgresChangeJournal(session).cleanup(
            datetime.now(UTC) + timedelta(days=31)
        )
        assert removed == 2

    expired = await api.get(f"{path}/events?after=1", headers=auth(boris))
    assert expired.status_code == 410 and expired.json() == {"code": "cursor_expired"}
    snapshot = (await api.get(f"{path}/messages", headers=auth(boris))).raise_for_status().json()
    assert snapshot["snapshot_seq"] == "2"
    assert [row["created_seq"] for row in snapshot["items"]] == ["1", "2"]
    empty = (await api.get(f"{path}/events?after=2", headers=auth(boris))).raise_for_status()
    assert empty.json()["events"] == [] and empty.json()["next_after"] == "2"

    assert await send_for_read(api, alice, chat) == "3"
    next_page = (await api.get(f"{path}/events?after=2", headers=auth(boris))).raise_for_status()
    assert [event["seq"] for event in next_page.json()["events"]] == ["3"]
    read = await api.put(
        f"{path}/read",
        headers=auth(boris),
        json={"membership_id": snapshot["membership_id"], "last_read_seq": "2"},
    )
    assert read.raise_for_status().json()["unread_count"] == 1


async def test_read_requires_a_valid_message_and_current_membership(
    api: AsyncClient, users: tuple[Session, Session], admin: Session
) -> None:
    alice, boris = users
    peer = await open_direct(api, boris, alice)
    position = await send_for_read(api, boris, peer)
    [chat] = (await api.get("chats", headers=auth(alice))).raise_for_status().json()["items"]
    path = f"chats/{chat['chat_id']}/read"
    body = {"membership_id": chat["membership_id"], "last_read_seq": position}
    assert (await api.put(path, headers=auth(admin), json=body)).status_code == 404
    foreign = {**body, "membership_id": peer["membership_id"]}
    assert (await api.put(path, headers=auth(alice), json=foreign)).status_code == 409
    for invalid in ("2", "0", "-1", "1.0", "not-a-number", str(2**63), 1):
        response = await api.put(path, headers=auth(alice), json={**body, "last_read_seq": invalid})
        assert response.status_code == 422, invalid
    [unchanged] = (await api.get("chats", headers=auth(alice))).raise_for_status().json()["items"]
    assert unchanged["last_read_seq"] == "0" and unchanged["unread_count"] == 1


async def test_read_is_monotone_across_devices_and_does_not_consume_chat_events(
    api: AsyncClient,
    users: tuple[Session, Session],
    alice_other_device: Session,
    engine: AsyncEngine,
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    peer = await open_direct(api, boris, alice)
    first = await send_for_read(api, boris, peer)
    own = await send_for_read(api, alice, chat)
    third = await send_for_read(api, boris, peer)
    last = await send_for_read(api, boris, peer)
    [before] = (await api.get("chats", headers=auth(alice))).raise_for_status().json()["items"]
    assert before["unread_count"] == 3

    async def read(device: Session, seq: str) -> dict[str, Any]:
        response = await api.put(
            f"chats/{chat['chat_id']}/read",
            headers=auth(device),
            json={"membership_id": chat["membership_id"], "last_read_seq": seq},
        )
        assert response.status_code == 200
        return response.json()

    expected = {"membership_id": chat["membership_id"], "last_event_seq": last}
    assert await read(alice, own) == {**expected, "last_read_seq": own, "unread_count": 2}
    [partial] = (await api.get("chats", headers=auth(boris))).raise_for_status().json()["items"]
    assert partial["read_receipts"] == [{"after_seq": "0", "through_seq": first}]
    ahead, behind = await asyncio.gather(read(alice, last), read(alice_other_device, third))
    assert ahead == {**expected, "last_read_seq": last, "unread_count": 0}
    assert behind in (ahead, {**expected, "last_read_seq": third, "unread_count": 1})
    assert await read(alice_other_device, first) == ahead
    for device in (alice, alice_other_device):
        [current] = (
            (await api.get("chats", headers=auth(device))).raise_for_status().json()["items"]
        )
        assert {key: current[key] for key in ahead} == ahead
        assert current["read_receipts"] == []
    [other] = (await api.get("chats", headers=auth(boris))).raise_for_status().json()["items"]
    assert other["last_read_seq"] == "0" and other["unread_count"] == 1
    assert other["read_receipts"] == [{"after_seq": "0", "through_seq": last}]
    async with engine.connect() as conn:
        assert await conn.scalar(text("SELECT count(*) FROM chat_events")) == 4
        assert await conn.scalar(text("SELECT last_event_seq FROM chats")) == 4


async def test_user_changed_for_first_read_reaches_reader_and_sender_once(
    app: FastAPI, api: AsyncClient, users: tuple[Session, Session], alice_other_device: Session
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    peer = await open_direct(api, boris, alice)

    async def ticket(device: Session) -> str:
        response = await api.post("sessions/ws-tickets", headers=auth(device))
        return response.raise_for_status().json()["ticket"]

    async with (
        web_socket(app, await ticket(alice)) as primary,
        web_socket(app, await ticket(alice_other_device)) as secondary,
        web_socket(app, await ticket(boris)) as sender,
    ):
        connections = (primary, secondary, sender)
        for events in connections:
            assert json.loads((await events.get())["text"]) == {"v": 1, "type": "ready"}
        change = {"v": 1, "type": "chat.changed", "chat_id": chat["chat_id"]}
        first = await send_for_read(api, boris, peer)
        for events in connections:
            assert json.loads((await events.get())["text"]) == {**change, "last_event_seq": first}

        path = f"chats/{chat['chat_id']}/read"
        body = {"membership_id": chat["membership_id"], "last_read_seq": first}
        assert (await api.put(path, headers=auth(alice), json=body)).status_code == 200
        for events in connections:
            assert json.loads((await events.get())["text"]) == {"v": 1, "type": "user.changed"}
        assert (await api.put(path, headers=auth(alice_other_device), json=body)).status_code == 200

        # A later commit is an ordered NOTIFY barrier. A second device acknowledging
        # the same position must not generate another hint for either account.
        second = await send_for_read(api, boris, peer)
        assert second == "2"
        for events in connections:
            assert json.loads((await events.get())["text"]) == {**change, "last_event_seq": second}

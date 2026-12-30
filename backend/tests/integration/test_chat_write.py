"""Cross the process boundary on the same commits, including failed responses."""

import asyncio
import os

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from tests.integration import test_api
from tests.integration.go_service import go_service
from tests.integration.test_api import open_direct
from tests.integration.test_forwarding import forward
from tests.integration.test_groups import group, membership
from tests.integration.test_message_actions import command, send

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.getenv("SIMPLECHAT_TEST_CHAT_WRITE_GO"), reason="Go writer comparison"
    ),
]
api = test_api.api
users = test_api.users
admin = test_api.admin


@pytest.fixture(autouse=True)
def forwarding(monkeypatch):
    monkeypatch.setenv("SIMPLECHAT_FORWARDING", "1")


@pytest.mark.parametrize("first,second", [("chat", "chat-write"), ("chat-write", "chat")])
async def test_switch_owners_across_retries(app, api, users, first, second, engine):
    alice, bob = users
    chat = await open_direct(api, alice, bob)
    headers = membership(alice, chat)
    path = f"chats/{chat['chat_id']}/messages"
    original = command("Одна строка\r\n🌍")
    app.chat_write = first
    sent = await send(api, alice, chat, original)
    app.chat_write = second
    retry = await api.post(path, json=original, headers=headers)
    assert retry.status_code == 200 and retry.json() == sent
    conflict = await api.post(path, json={**original, "text": "Другое"}, headers=headers)
    assert conflict.status_code == 409 and conflict.json() == {"code": "idempotency_conflict"}
    item = f"messages/{sent['message_id']}"
    app.chat_actions = second
    edited = await api.patch(item, headers=headers, json={"text": "🌍", "expected_version": 1})
    assert edited.status_code == 200 and edited.json()["content_version"] == 2
    app.chat_actions = first
    stale = await api.patch(item, headers=headers, json={"text": "x", "expected_version": 1})
    assert stale.status_code == 409 and stale.json()["current"] == edited.json()
    assert (await api.put(item + "/reactions/like", headers=headers)).status_code == 200
    app.chat_actions = second
    deleted = await api.delete(item, headers=headers)
    assert deleted.status_code == 200 and deleted.json()["deleted_at"]
    app.chat_write = first
    assert (await api.post(path, json=original, headers=headers)).json() == deleted.json()
    async with engine.connect() as conn:
        assert (await conn.execute(text("SELECT count(*) FROM service_outbox"))).scalar() == 0
        assert (await conn.execute(text("SELECT count(*) FROM messages"))).scalar() == 1
        assert (await conn.execute(text("SELECT last_event_seq FROM chats"))).scalar() == 4


async def test_inflight_retry_across_processes(app, api, users):
    alice, bob = users
    source = await group(api, alice)
    target = await open_direct(api, alice, bob)
    original = await send(api, alice, source, command("Оригинал"))
    copy = forward(source, original)
    path = f"chats/{target['chat_id']}/messages"
    headers = membership(alice, target)
    # Choose the owner per ASGI request, without racing over mutable config.

    async with AsyncClient(
        transport=ASGITransport(app=app.apps["chat"]),
        base_url="https://chat.test/v1/",
        headers=api.headers,
    ) as python:
        responses = await asyncio.gather(
            *(client.post(path, headers=headers, json=copy) for client in (python, api))
        )
    assert sorted(r.status_code for r in responses) == [200, 201]
    assert responses[0].json() == responses[1].json()
    assert responses[0].json()["forwarded_from"] == {"author_display_name": "Alice"}
    assert (
        await api.post(
            path,
            headers=headers,
            json={**command("same"), "client_message_id": copy["client_message_id"]},
        )
    ).status_code == 409


async def test_matching_errors_on_http_validation(app, api, users):
    alice, bob = users
    chat = await open_direct(api, alice, bob)
    path = f"chats/{chat['chat_id']}/messages"
    headers = membership(alice, chat)
    base = command("текст")
    for patch in (
        {"text": None},
        {"kind": "other"},
        {"wrong": True},
        {"mentions": None},
        {"text": " "},
        {"text": "x" * 4097},
        {"client_message_id": None},
        {"kind": "voice", "asset_id": chat["chat_id"]},
    ):
        replies = []
        for owner in ("chat", "chat-write"):
            app.chat_write = owner
            result = await api.post(path, headers=headers, json=base | patch)
            replies.append((result.status_code, result.json()))
        assert replies[0] == replies[1]
        assert replies[0][0] == 422


async def test_writer_refuses_role_drift(app, chat_admin):
    await chat_admin.execute("GRANT DELETE ON service_outbox TO sc_chat_write")
    with pytest.raises(RuntimeError, match="chat-write exited during startup"):
        async with go_service(
            app.cluster.go_writer_url,
            app.cluster.settings.web_origin,
            app.apps["identity"],
            writer=True,
        ):
            pytest.fail("The writer must never be able to acknowledge publisher rows")


async def test_unicode_and_mention_wire_format(app, api, users):
    alice, bob = users
    chat = await group(api, alice)
    base = command("🌍 @alice")
    path = f"chats/{chat['chat_id']}/messages"
    headers = membership(alice, chat)
    for first, second, offset in [("chat", "chat-write", 2.0), ("chat-write", "chat", "2")]:
        original = command(base["text"]) | {
            "mentions": [{"account_id": alice["profile"]["account_id"], "start": offset, "end": 8}]
        }
        app.chat_write = first
        sent = await send(api, alice, chat, original)
        assert sent["mentions"][0]["start"] == 2
        app.chat_write = second
        assert (await api.post(path, json=original, headers=headers)).json() == sent
        invalid = (
            '{"kind":"text","text":"\\ud800","client_message_id":"'
            + base["client_message_id"]
            + '"}'
        )
        response = await api.post(
            path, headers=headers | {"Content-Type": "application/json"}, content=invalid
        )
        assert response.status_code == 422

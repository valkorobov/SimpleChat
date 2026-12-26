"""Replies are live, one-level references scoped to the current chat membership."""

import asyncio
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.integration import test_api
from tests.integration.test_api import Session, auth, open_direct
from tests.integration.test_groups import account, group, items, join, membership
from tests.integration.test_message_actions import command, send

pytestmark = pytest.mark.integration
api = test_api.api
admin = test_api.admin
users = test_api.users


def reply(value: str, original: dict[str, Any]) -> dict[str, Any]:
    return {**command(value), "reply_to_message_id": original["message_id"]}


def marker(original: dict[str, Any]) -> dict[str, Any]:
    return {
        key: original[key] for key in ("message_id", "created_seq", "updated_seq", "deleted_at")
    }


async def test_cookie_and_bearer_sessions_exchange_replies(
    app: FastAPI, api: AsyncClient, users: tuple[Session, Session]
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    path = f"chats/{chat['chat_id']}/messages"
    original = await send(api, alice, chat, command("На месте?"))
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://chat.test/v1/",
        headers={
            "X-SimpleChat-Client": "web",
            "Origin": "https://chat.test",
            "X-CSRF-Protection": "1",
        },
    ) as web:
        login = {"login": "private_boris", "password": test_api.PASSWORD}
        session = (await web.post("sessions", json=login)).raise_for_status().json()
        web.headers["X-Session-Id"] = session["session_id"]
        listing = (await web.get("chats")).raise_for_status().json()
        assert listing["capabilities"]["replies"] is True
        [peer] = listing["items"]
        sent = await web.post(
            path, headers={"X-Membership-Id": peer["membership_id"]}, json=reply("Да", original)
        )
        answer = sent.raise_for_status().json()
        [latest] = await items(api, alice, path + "?limit=1")
        assert latest["reply_to"] == answer["reply_to"] and "client_message_id" not in latest
        followup = await send(api, alice, chat, reply("Иду", latest))
        page = (await web.get(f"{path}/{answer['message_id']}/context")).raise_for_status().json()
        assert page["items"][1] == answer
        assert page["items"][2]["reply_to"] == followup["reply_to"]
        assert "client_message_id" not in page["items"][2]


async def test_reply_is_one_level_and_follows_changes_without_extra_events(
    api: AsyncClient, users: tuple[Session, Session]
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    peer = await open_direct(api, boris, alice)
    base = f"chats/{chat['chat_id']}"
    author, reader = membership(alice, chat), membership(boris, peer)
    preview = "я" * 159 + "📍"
    original = await send(api, alice, chat, command(preview + " за пределами цитаты"))
    assert "reply_to" not in original
    path = f"messages/{original['message_id']}"
    sent = await send(api, boris, peer, reply("Здесь", original))
    quote = {
        "message_id": original["message_id"],
        "created_seq": "1",
        "updated_seq": "1",
        "sender_id": account(alice),
        "kind": "text",
        "text": preview,
    }
    assert sent["reply_to"] == quote
    listing = (await api.get("chats", headers=auth(alice))).raise_for_status().json()
    assert listing["capabilities"]["replies"] is True
    [row] = listing["items"]
    assert row["unread_count"] == 1 and row["last_event_seq"] == "2"
    assert row["last_message"]["text"] == "Здесь" and "reply_to" not in row["last_message"]
    delta = (await api.get(f"{base}/events?after=1", headers=auth(boris))).raise_for_status().json()
    assert delta["events"] == [
        {"seq": "2", "kind": "message.created", "entity_id": sent["message_id"]}
    ]
    assert delta["messages"] == [sent]

    updated = await api.patch(path, headers=author, json={"text": "У входа", "expected_version": 1})
    assert updated.raise_for_status().json()["updated_seq"] == "3"
    quote.update(text="У входа", updated_seq="3")
    [latest] = await items(api, alice, f"{base}/messages?limit=1")
    assert latest["reply_to"] == quote and latest["updated_seq"] == "2"
    response_path = f"messages/{sent['message_id']}"
    reacted = await api.put(f"{response_path}/reactions/heart", headers=author)
    assert reacted.raise_for_status().json()["reply_to"] == quote
    edit = {"text": "Да, здесь", "expected_version": 1}
    retarget = await api.patch(
        response_path, headers=reader, json={**edit, "reply_to_message_id": None}
    )
    assert retarget.status_code == 422
    changed = (await api.patch(response_path, headers=reader, json=edit)).raise_for_status().json()
    assert changed["reply_to"] == quote and changed["updated_seq"] == "5"
    conflict = await api.patch(response_path, headers=reader, json=edit)
    assert conflict.status_code == 409 and conflict.json()["current"] == changed

    nested = await send(api, boris, peer, reply("В семь", changed))
    assert nested["reply_to"] == {
        "message_id": sent["message_id"],
        "created_seq": "2",
        "updated_seq": "5",
        "sender_id": account(boris),
        "kind": "text",
        "text": "Да, здесь",
    }
    deleted = (await api.delete(path, headers=author)).raise_for_status().json()
    delta = (await api.get(f"{base}/events?after=6", headers=auth(alice))).raise_for_status().json()
    assert delta["events"] == [
        {"seq": "7", "kind": "message.deleted", "entity_id": original["message_id"]}
    ]
    assert delta["messages"] == [deleted]
    [_, visible, child] = await items(api, boris, f"{base}/messages")
    assert visible == {**changed, "reply_to": marker(deleted)}
    assert child == nested
    removed = (await api.delete(response_path, headers=reader)).raise_for_status().json()
    assert "reply_to" not in removed
    [_, hidden, child] = await items(api, alice, f"{base}/messages")
    assert "reply_to" not in hidden and child["reply_to"] == marker(removed)


async def test_retry_resolves_the_original_command_before_checking_a_deleted_target(
    api: AsyncClient, users: tuple[Session, Session]
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    path = f"chats/{chat['chat_id']}/messages"
    headers = membership(alice, chat)
    original = await send(api, alice, chat, command("Первое"))
    plain = command("Второе")
    other = await send(api, alice, chat, plain)
    body = reply("Ответ", original)
    copies = await asyncio.gather(*(api.post(path, headers=headers, json=body) for _ in range(2)))
    assert sorted(result.status_code for result in copies) == [200, 201]
    sent = copies[0].json()
    assert sent == copies[1].json()
    deleted = await api.delete(f"messages/{original['message_id']}", headers=headers)
    replay = await api.post(path, headers=headers, json=body)
    assert replay.status_code == 200
    assert replay.json() == {**sent, "reply_to": marker(deleted.raise_for_status().json())}
    for changed in (
        {**body, "reply_to_message_id": other["message_id"]},
        {key: value for key, value in body.items() if key != "reply_to_message_id"},
        {**plain, "reply_to_message_id": other["message_id"]},
    ):
        denied = await api.post(path, headers=headers, json=changed)
        assert denied.status_code == 409 and denied.json() == {"code": "idempotency_conflict"}
    fresh = await api.post(path, headers=headers, json=reply("Ответ", original))
    assert fresh.status_code == 409 and fresh.json() == {"code": "reply_target_deleted"}
    [row] = await items(api, boris)
    assert row["unread_count"] == 2 and row["last_event_seq"] == "4"
    delta = await api.get(f"chats/{chat['chat_id']}/events?after=2&limit=1", headers=auth(alice))
    assert delta.raise_for_status().json()["messages"] == [replay.json()]


async def test_reply_and_concurrent_target_deletion_serialize_without_a_sequence_gap(
    api: AsyncClient, users: tuple[Session, Session]
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    peer = await open_direct(api, boris, alice)
    original = await send(api, alice, chat, command("Удалить"))
    path = f"chats/{chat['chat_id']}/messages"
    result, deleted = await asyncio.gather(
        api.post(path, headers=membership(boris, peer), json=reply("Ответ", original)),
        api.delete(f"messages/{original['message_id']}", headers=membership(alice, chat)),
    )
    removed = deleted.raise_for_status().json()
    history = await items(api, boris, path)
    if result.status_code == 201:
        assert removed["updated_seq"] == "3" and result.json()["created_seq"] == "2"
        assert history[1:] == [{**result.json(), "reply_to": marker(removed)}]
    else:
        assert result.status_code == 409 and result.json() == {"code": "reply_target_deleted"}
        assert removed["updated_seq"] == "2" and len(history) == 1


async def test_foreign_target_is_indistinguishable_from_missing_and_blocks_prevent_replies(
    api: AsyncClient, users: tuple[Session, Session], admin: Session
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    peer = await open_direct(api, boris, alice)
    foreign = await group(api, alice)
    private = await send(api, alice, foreign, command("Другой чат"))
    path = f"chats/{chat['chat_id']}/messages"
    for fields in ({"reply_to": private}, {"reply_to_message_id": "invalid"}):
        invalid = await api.post(
            path, headers=membership(alice, chat), json={**command("Ответ"), **fields}
        )
        assert invalid.status_code == 422
    for target in (str(uuid4()), private["message_id"]):
        body = {**command("Ответ"), "reply_to_message_id": target}
        for denied in (
            await api.post(path, headers=membership(alice, chat), json=body),
            await api.get(f"{path}/{target}/context", headers=auth(boris)),
        ):
            assert denied.status_code == 404 and denied.json() == {"code": "message_not_found"}
    original = await send(api, alice, chat, command("Личное"))
    assert original["created_seq"] == "1"
    context = f"{path}/{original['message_id']}/context"
    assert (await api.get(context, headers=auth(admin))).status_code == 404
    assert (await api.put(f"blocks/{account(boris)}", headers=auth(alice))).status_code == 204
    for user, member in ((alice, chat), (boris, peer)):
        denied = await api.post(path, headers=membership(user, member), json=reply("Нет", original))
        assert denied.status_code == 403 and denied.json() == {"code": "blocked"}
        assert (await items(api, user, context))[0]["message_id"] == original["message_id"]


async def test_group_quotes_use_the_original_author_and_current_membership(
    api: AsyncClient, users: tuple[Session, Session]
) -> None:
    alice, boris = users
    chat = await group(api, alice)
    peer = await join(api, alice, chat, boris)
    base = f"chats/{chat['chat_id']}"
    old = membership(boris, peer)
    original = await send(api, alice, chat, command("Когда?"))
    context = f"{base}/messages/{original['message_id']}/context"
    mention = {"account_id": account(alice), "start": 0, "end": 6}
    body = {**reply("@alice В семь", original), "mentions": [mention]}
    sent = await send(api, boris, peer, body)
    assert sent["author"] == boris["profile"] and sent["mentions"] == [mention]
    assert sent["reply_to"]["author"] == alice["profile"]
    assert sent["reply_to"]["sender_id"] == account(alice)
    [latest] = await items(api, alice, f"{base}/messages?limit=1")
    assert latest["reply_to"] == sent["reply_to"]
    assert (await api.post(f"{base}/leave", headers=old)).status_code == 204
    assert (await api.get(context, headers=auth(boris))).status_code == 404
    assert (await api.post(f"{base}/messages", headers=old, json=body)).status_code == 404
    current = await join(api, alice, chat, boris)
    denied = await api.post(f"{base}/messages", headers=old, json=body)
    assert denied.status_code == 409 and denied.json() == {"code": "stale_membership"}
    page = (await api.get(context, headers=auth(boris))).raise_for_status().json()
    assert page["membership_id"] == current["membership_id"] != peer["membership_id"]
    assert page["items"][-1] == sent and not page["has_before"] and not page["has_after"]
    child = await send(api, boris, current, reply("Уточню", sent))
    assert child["reply_to"]["author"] == boris["profile"]
    assert "mentions" not in child["reply_to"]
    deleted = await api.delete(f"messages/{sent['message_id']}", headers=membership(alice, chat))
    removed = deleted.raise_for_status().json()
    rows = await items(api, boris, f"{base}/messages/{sent['message_id']}/context")
    assert rows[1]["deleted_at"] == removed["deleted_at"] and "reply_to" not in rows[1]
    assert rows[2]["reply_to"] == marker(removed)


async def test_context_counts_messages_across_event_gaps_in_a_hundred_thousand_rows(
    api: AsyncClient, users: tuple[Session, Session], engine: AsyncEngine
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    peer = await open_direct(api, boris, alice)
    path = f"chats/{chat['chat_id']}/messages"
    first = await send(api, alice, chat, command("Первое"))
    heart = f"messages/{first['message_id']}/reactions/heart"
    assert (await api.put(heart, headers=membership(boris, peer))).status_code == 200
    # Keep a real first message, reaction gaps at both ends and a reply outside the first window.
    async with engine.begin() as writer:
        # Seed history without scheduling 99,998 push jobs for the test broker.
        await writer.execute(text("SET LOCAL simplechat.service = 'fixture'"))
        params = {"chat": UUID(chat["chat_id"]), "sender": UUID(account(alice))}
        await writer.execute(
            text("""
                WITH inserted AS (
                    INSERT INTO messages (id, chat_id, sender_id, client_message_id,
                        submission_digest, kind, text, created_seq, updated_seq,
                        content_version, created_at)
                    SELECT gen_random_uuid(), :chat, :sender, gen_random_uuid(),
                        decode(repeat('00', 32), 'hex'), 'text', 'Строка ' || n, n, n, 1, now()
                    FROM generate_series(3, 100000) AS n
                    RETURNING chat_id, created_seq, id
                )
                INSERT INTO chat_events (chat_id, seq, kind, entity_id)
                SELECT chat_id, created_seq, 'message.created', id FROM inserted
            """),
            params,
        )
        await writer.execute(text("UPDATE chats SET last_event_seq=100000 WHERE id=:chat"), params)
    assert (await api.delete(heart, headers=membership(boris, peer))).status_code == 200
    last = await send(api, alice, chat, reply("Последнее", first))
    assert last["created_seq"] == "100002"
    assert last["reply_to"]["updated_seq"] == "100001"
    [twenty_before] = await items(api, boris, f"{path}?before=23&limit=1")
    [middle] = await items(api, boris, f"{path}?before=50001&limit=1")
    [twenty_after] = await items(api, boris, f"{path}?before=99982&limit=1")
    [before] = await items(api, boris)
    for target, expected, has_before, has_after in (
        (first, [1, *range(3, 23)], False, True),
        (twenty_before, [1, *range(3, 43)], False, True),
        (middle, range(49980, 50021), True, True),
        (twenty_after, [*range(99961, 100001), 100002], True, False),
        (last, [*range(99981, 100001), 100002], True, False),
    ):
        result = await api.get(f"{path}/{target['message_id']}/context", headers=auth(boris))
        page = result.raise_for_status().json()
        assert page["membership_id"] == peer["membership_id"] and page["snapshot_seq"] == "100002"
        assert page["has_before"] is has_before and page["has_after"] is has_after
        assert [row["created_seq"] for row in page["items"]] == list(map(str, expected))
        assert all("client_message_id" not in row for row in page["items"])
    assert page["items"][-1]["reply_to"] == last["reply_to"]
    [after] = await items(api, boris)
    assert before["last_read_seq"] == after["last_read_seq"] == "0"
    assert before["unread_count"] == after["unread_count"] == 100_000

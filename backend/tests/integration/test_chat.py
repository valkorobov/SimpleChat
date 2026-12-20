"""Message history and submission boundaries across devices and chat memberships."""

import asyncio
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.integration import test_api
from tests.integration.test_api import Session, auth, open_direct, send_for_read

pytestmark = pytest.mark.integration

# These fixtures are local to the API acceptance suite.
api = test_api.api
admin = test_api.admin
users = test_api.users
alice_other_device = test_api.alice_other_device


async def test_submission_key_is_shared_across_devices_but_private_to_each_author(
    api: AsyncClient, users: tuple[Session, Session], alice_other_device: Session
) -> None:
    alice, boris = users
    left = await open_direct(api, alice, boris)
    right = await open_direct(api, boris, alice)
    path = f"chats/{left['chat_id']}/messages"
    key = str(uuid4())

    async def send(device: Session, membership: str, message: str) -> Response:
        return await api.post(
            path,
            headers={**auth(device), "X-Membership-Id": membership},
            json={"kind": "text", "client_message_id": key, "text": message},
        )

    first, retry, peer = await asyncio.gather(
        send(alice, left["membership_id"], "От Алисы"),
        send(alice_other_device, left["membership_id"], "От Алисы"),
        send(boris, right["membership_id"], "От Бориса"),
    )
    assert sorted([first.status_code, retry.status_code]) == [200, 201]
    assert first.json() == retry.json()
    assert peer.status_code == 201
    assert first.json()["message_id"] != peer.json()["message_id"]
    assert first.json()["text"] == "От Алисы" and peer.json()["text"] == "От Бориса"

    for viewer, own, other in ((alice_other_device, first, peer), (boris, peer, first)):
        history = (await api.get(path, headers=auth(viewer))).raise_for_status().json()
        assert [row["created_seq"] for row in history["items"]] == ["1", "2"]
        by_sender = {row["sender_id"]: row for row in history["items"]}
        assert by_sender[viewer["profile"]["account_id"]] == own.json()
        assert own.json()["client_message_id"] == key
        public = other.json()
        del public["client_message_id"]
        public.update(can_edit=False, can_delete=False)
        assert by_sender[public["sender_id"]] == public


async def test_replaced_membership_invalidates_pending_sends_and_replays(
    api: AsyncClient, users: tuple[Session, Session], engine: AsyncEngine
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    path = f"chats/{chat['chat_id']}/messages"
    original = {**auth(alice), "X-Membership-Id": chat["membership_id"]}
    accepted = {"kind": "text", "text": "Отправлено", "client_message_id": str(uuid4())}
    pending = {"kind": "text", "text": "В очереди", "client_message_id": str(uuid4())}
    sent = await api.post(path, headers=original, json=accepted)
    assert sent.status_code == 201

    # Direct chats have no rejoin route. Replace only the membership in the isolated DB.
    replacement = uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE memberships SET id = :new_id WHERE id = :old_id"),
            {"new_id": replacement, "old_id": UUID(chat["membership_id"])},
        )

    for body in (accepted, pending):
        denied = await api.post(path, headers=original, json=body)
        assert denied.status_code == 409 and denied.json() == {"code": "stale_membership"}
    snapshot = (await api.get(path, headers=auth(alice))).raise_for_status().json()
    assert snapshot["membership_id"] == str(replacement)
    assert snapshot["snapshot_seq"] == "1" and snapshot["items"] == [sent.json()]

    current = {**auth(alice), "X-Membership-Id": snapshot["membership_id"]}
    replay = await api.post(path, headers=current, json=accepted)
    assert replay.status_code == 200 and replay.json() == sent.json()
    fresh = await api.post(path, headers=current, json=pending)
    assert fresh.status_code == 201 and fresh.json()["created_seq"] == "2"


async def test_unicode_text_limits_and_previews_use_normalized_code_points(
    api: AsyncClient, users: tuple[Session, Session]
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    path = f"chats/{chat['chat_id']}/messages"
    headers = {**auth(alice), "X-Membership-Id": chat["membership_id"]}
    command = {"kind": "text", "client_message_id": str(uuid4())}
    preview = "я" * 159 + "🌙"
    prefix = preview + "\n"
    normalized = prefix + "🦊" * (4096 - len(prefix))
    for invalid in (" \t\r\n", "до\x00после", normalized + "!"):
        denied = await api.post(path, headers=headers, json={**command, "text": invalid})
        assert denied.status_code == 422

    # The raw payload exceeds 4096 characters by one until CRLF becomes LF.
    raw = normalized.replace("\n", "\r\n")
    sent = await api.post(path, headers=headers, json={**command, "text": raw})
    assert sent.status_code == 201 and sent.json()["created_seq"] == "1"
    replay = await api.post(path, headers=headers, json={**command, "text": normalized})
    assert replay.status_code == 200 and replay.json() == sent.json()
    [item] = (await api.get("chats", headers=auth(boris))).raise_for_status().json()["items"]
    assert item["last_message"]["text"] == preview
    [message] = (await api.get(path, headers=auth(boris))).raise_for_status().json()["items"]
    assert message["message_id"] == item["last_message"]["message_id"]
    assert message["text"] == normalized


async def test_history_before_cursor_is_stable_when_new_messages_arrive(
    api: AsyncClient, users: tuple[Session, Session]
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    path = f"chats/{chat['chat_id']}"
    for _ in range(4):
        await send_for_read(api, alice, chat)
    latest = await api.get(f"{path}/messages", headers=auth(boris), params={"limit": 2})
    page = latest.raise_for_status().json()
    assert page["snapshot_seq"] == "4" and page["has_more"]
    assert [row["created_seq"] for row in page["items"]] == ["3", "4"]

    assert await send_for_read(api, alice, chat) == "5"
    earlier = await api.get(
        f"{path}/messages",
        headers=auth(boris),
        params={"before": page["items"][0]["created_seq"], "limit": 2},
    )
    older = earlier.raise_for_status().json()
    assert older["snapshot_seq"] == "5" and not older["has_more"]
    assert [row["created_seq"] for row in older["items"]] == ["1", "2"]
    delta = await api.get(
        f"{path}/events", headers=auth(boris), params={"after": page["snapshot_seq"]}
    )
    [arrival] = delta.raise_for_status().json()["messages"]
    assert arrival["created_seq"] == "5"

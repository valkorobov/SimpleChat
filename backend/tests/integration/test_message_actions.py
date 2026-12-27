"""Author and moderator actions, Unicode mentions, and delta synchronization."""

import asyncio
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.integration import test_api
from tests.integration.test_api import Session, auth, open_direct
from tests.integration.test_groups import Chat, account, group, items, join, membership

pytestmark = pytest.mark.integration
api = test_api.api
admin = test_api.admin
users = test_api.users
alice_other_device = test_api.alice_other_device


def command(body: str) -> dict[str, Any]:
    return {"text": body, "kind": "text", "client_message_id": str(uuid4())}


async def send(
    api: AsyncClient, sender: Session, chat: Chat, body: dict[str, Any]
) -> dict[str, Any]:
    reply = await api.post(
        f"chats/{chat['chat_id']}/messages", headers=membership(sender, chat), json=body
    )
    assert reply.status_code == 201
    return reply.json()


async def test_two_devices_edit_one_version_without_losing_the_winning_text(
    api: AsyncClient, users: tuple[Session, Session], alice_other_device: Session
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    body = command("Оригинал")
    sent = await send(api, alice, chat, body)
    assert sent["can_edit"] and sent["can_delete"]
    path = f"messages/{sent['message_id']}"
    base = f"chats/{chat['chat_id']}"

    async def edit(device: Session, value: str, version: int) -> Response:
        return await api.patch(
            path,
            headers=membership(device, chat),
            json={"text": value, "expected_version": version},
        )

    assert (await edit(alice, "  ", 1)).status_code == 422
    assert (await edit(alice, "я" * 4097, 1)).status_code == 422
    replies = await asyncio.gather(
        edit(alice, "С компьютера", 1), edit(alice_other_device, "С телефона", 1)
    )
    assert sorted(reply.status_code for reply in replies) == [200, 409]
    changed = next(reply.json() for reply in replies if reply.is_success)
    conflict = next(reply.json() for reply in replies if not reply.is_success)
    assert conflict == {"code": "version_conflict", "current": changed}
    assert changed["text"] in {"С компьютера", "С телефона"} and changed["edited_at"]
    assert changed["created_at"] == sent["created_at"] and changed["created_seq"] == "1"
    assert changed["updated_seq"] == "2" and changed["content_version"] == 2
    same = await edit(alice, changed["text"], 2)
    assert same.raise_for_status().json() == changed
    replay = await api.post(f"{base}/messages", headers=membership(alice, chat), json=body)
    assert replay.status_code == 200 and replay.json() == changed
    modified = await api.post(
        f"{base}/messages", headers=membership(alice, chat), json={**body, "text": changed["text"]}
    )
    assert modified.status_code == 409 and modified.json() == {"code": "idempotency_conflict"}
    [preview] = await items(api, boris)
    assert preview["last_message"]["text"] == changed["text"]
    assert preview["unread_count"] == 1 and preview["last_event_seq"] == "2"
    page = (await api.get(f"{base}/events?after=1", headers=auth(alice))).raise_for_status().json()
    assert page["events"] == [
        {"seq": "2", "kind": "message.edited", "entity_id": sent["message_id"]}
    ]
    assert page["messages"] == [changed]


async def test_reactions_are_per_account_and_can_race_with_edits_without_incrementing_version(
    api: AsyncClient, users: tuple[Session, Session], alice_other_device: Session
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    peer = await open_direct(api, boris, alice)
    sent = await send(api, boris, peer, command("До"))
    path = f"messages/{sent['message_id']}"
    base = f"chats/{chat['chat_id']}"
    first = membership(alice, chat)
    second = membership(alice_other_device, chat)
    author = membership(boris, peer)
    heart = f"{path}/reactions/heart"
    assert (await api.put(f"{path}/reactions/arbitrary", headers=first)).status_code == 422
    placed, repeat = await asyncio.gather(
        api.put(heart, headers=first), api.put(heart, headers=second)
    )
    assert placed.raise_for_status().json() == repeat.raise_for_status().json()
    assert placed.json()["reactions"] == [{"emoji_id": "heart", "count": 1, "mine": True}]
    assert placed.json()["content_version"] == 1 and placed.json()["updated_seq"] == "2"
    [other] = await items(api, boris, f"{base}/messages")
    assert other["reactions"] == [{"emoji_id": "heart", "count": 1, "mine": False}]
    edit, react = await asyncio.gather(
        api.patch(path, headers=author, json={"text": "После", "expected_version": 1}),
        api.put(f"{path}/reactions/fire", headers=first),
    )
    assert edit.status_code == react.status_code == 200
    with_both = (await api.put(heart, headers=author)).raise_for_status().json()
    assert with_both["updated_seq"] == "5" and with_both["created_seq"] == "1"
    assert with_both["content_version"] == 2 and with_both["text"] == "После"
    assert {r["emoji_id"]: (r["count"], r["mine"]) for r in with_both["reactions"]} == {
        "heart": (2, True),
        "fire": (1, False),
    }
    removed = (await api.delete(heart, headers=first)).raise_for_status().json()
    assert removed == (await api.delete(heart, headers=second)).raise_for_status().json()
    assert {r["emoji_id"]: (r["count"], r["mine"]) for r in removed["reactions"]} == {
        "heart": (1, False),
        "fire": (1, True),
    }
    [unread] = await items(api, alice)
    assert unread["unread_count"] == 1 and unread["last_read_seq"] == "0"
    assert unread["last_event_seq"] == "6"
    # Even a single reaction event must supply the current state without skipping intervening changes.
    page = (
        (await api.get(f"{base}/events?after=1&limit=1", headers=auth(alice)))
        .raise_for_status()
        .json()
    )
    assert page["next_after"] == "2" and page["has_more"]
    assert page["events"] == [
        {"seq": "2", "kind": "reaction.changed", "entity_id": sent["message_id"]}
    ]
    assert page["messages"] == [removed] and removed["updated_seq"] == "6"
    assert "client_message_id" not in removed
    page = (await api.get(f"{base}/events?after=2", headers=auth(alice))).raise_for_status().json()
    assert len(page["events"]) == 4 and page["messages"] == [removed]


async def test_deletion_is_irreversible_and_replay_and_event_pages_only_return_a_marker(
    api: AsyncClient, users: tuple[Session, Session], engine: AsyncEngine
) -> None:
    alice, boris = users
    chat = await group(api, alice)
    peer = await join(api, alice, chat, boris)
    base = f"chats/{chat['chat_id']}"
    author = membership(alice, chat)
    viewer = membership(boris, peer)
    await send(api, alice, chat, command("Сохранить"))
    body = command("@boris личный текст")
    body["mentions"] = [{"account_id": account(boris), "start": 0, "end": 6}]
    sent = await send(api, alice, chat, body)
    path = f"messages/{sent['message_id']}"
    reaction = f"{path}/reactions/like"
    assert (await api.put(reaction, headers=viewer)).status_code == 200
    edit = {"text": "Исправленный текст @boris", "expected_version": 1}
    end = len(edit["text"])
    edit["mentions"] = [{"account_id": account(boris), "start": end - 6, "end": end}]
    assert (await api.patch(path, headers=author, json=edit)).status_code == 200
    [before] = await items(api, boris)
    assert before["unread_count"] == 2
    deleted = (await api.delete(path, headers=author)).raise_for_status().json()
    assert deleted["created_seq"] == sent["created_seq"]
    assert deleted["content_version"] == 3 and deleted["deleted_at"]
    assert deleted["text"] == "" and deleted["mentions"] == deleted["reactions"] == []
    assert not deleted["can_edit"] and not deleted["can_delete"]
    assert (await api.delete(path, headers=author)).raise_for_status().json() == deleted
    replay = await api.post(f"{base}/messages", headers=author, json=body)
    assert replay.status_code == 200 and replay.json() == deleted
    for denied in (
        await api.patch(
            path, headers=author, json={"text": "Запоздалая правка", "expected_version": 2}
        ),
        await api.put(reaction, headers=viewer),
    ):
        assert denied.status_code == 409 and denied.json()["code"] == "message_deleted"
    [after] = await items(api, boris)
    assert after["unread_count"] == 1 and after["last_event_seq"] == deleted["updated_seq"]
    preview = after["last_message"]
    assert preview["deleted_at"] == deleted["deleted_at"] and preview["text"] == ""
    assert (
        preview["message_id"] == sent["message_id"]
        and preview["created_seq"] == sent["created_seq"]
    )
    retained, marker = await items(api, boris, f"{base}/messages")
    assert retained["text"] == "Сохранить" and "client_message_id" not in marker
    delta = await api.get(f"{base}/events?after={retained['created_seq']}", headers=auth(boris))
    page = delta.raise_for_status().json()
    assert [event["kind"] for event in page["events"]] == [
        "message.created",
        "reaction.changed",
        "message.edited",
        "message.deleted",
    ]
    assert page["messages"] == [marker]
    assert marker["text"] == "" and marker["mentions"] == marker["reactions"] == []
    assert "личный текст" not in delta.text and "Исправленный текст" not in delta.text
    async with engine.connect() as conn:
        stored = await conn.execute(
            text(
                "SELECT text, mentions, (SELECT count(*) FROM message_reactions WHERE message_id=:id) "
                "FROM messages WHERE id=:id"
            ),
            {"id": UUID(sent["message_id"])},
        )
        assert stored.one()._tuple() == ("", [], 0)


async def test_mentions_use_normalized_code_points_and_stable_group_member_ids(
    api: AsyncClient, users: tuple[Session, Session], admin: Session, identity_engine: AsyncEngine
) -> None:
    alice, boris = users
    chat = await group(api, alice)
    await join(api, alice, chat, boris)
    path = f"chats/{chat['chat_id']}/messages"
    headers = membership(alice, chat)
    prefix = "👩🏽‍🚀🚀 Привет!\n"
    original = prefix + "@boris"
    mention = {"account_id": account(boris), "start": len(prefix), "end": len(original)}
    body = command(original.replace("\n", "\r\n"))
    for invalid in (
        [mention, mention],
        [{**mention, "start": len(prefix) + 1}],
        [{**mention, "end": len(original) + 1}],
        [{**mention, "account_id": account(alice)}],
    ):
        denied = await api.post(path, headers=headers, json={**body, "mentions": invalid})
        assert denied.status_code == 422 and denied.json()["code"] == "invalid_mentions"
    outsider = await api.post(
        path,
        headers=headers,
        json={
            **command("@admin"),
            "mentions": [{"account_id": account(admin), "start": 0, "end": 6}],
        },
    )
    assert outsider.status_code == 422 and outsider.json()["code"] == "invalid_mentions"
    sent = await send(api, alice, chat, {**body, "mentions": [mention]})
    assert sent["text"] == original and sent["mentions"] == [mention]
    same_text = await api.post(path, headers=headers, json=body)
    assert same_text.status_code == 409 and same_text.json()["code"] == "idempotency_conflict"
    plain = await send(api, alice, chat, command(original))
    assert plain["mentions"] == []

    await join(api, alice, chat, admin)
    # Simulate the former handle being assigned to a different participant.
    async with identity_engine.begin() as writer:
        for user, username, days in ((boris, "new_boris", 0), (admin, "boris", 91)):
            await writer.execute(
                text(
                    "UPDATE profiles SET username=:name, "
                    "username_changed_at=(SELECT max(created_at) FROM accounts) + :days * interval '1 day' "
                    "WHERE account_id=:user"
                ),
                {"name": username, "days": days, "user": UUID(account(user))},
            )
    updated = await api.patch(
        f"messages/{sent['message_id']}",
        headers=headers,
        json={"text": original + "!", "expected_version": 1, "mentions": [mention]},
    )
    assert updated.raise_for_status().json()["mentions"] == [mention]
    replay = await api.post(path, headers=headers, json={**body, "mentions": [mention]})
    assert replay.status_code == 200 and replay.json() == updated.json()
    forged = await api.post(
        path, headers=headers, json={**command(original), "mentions": [mention]}
    )
    assert forged.status_code == 422 and forged.json()["code"] == "invalid_mentions"
    linked = await send(
        api,
        alice,
        chat,
        {**command(original), "mentions": [{**mention, "account_id": account(admin)}]},
    )
    assert linked["mentions"][0]["account_id"] == account(admin)
    mixed = [
        mention,
        {"account_id": account(admin), "start": len(original) + 1, "end": len(original) + 7},
    ]
    edit = {"text": original + " @boris", "expected_version": 2, "mentions": mixed}
    path = f"messages/{sent['message_id']}"
    both = await api.patch(path, headers=headers, json=edit)
    assert both.raise_for_status().json()["mentions"] == mixed
    mixed[1]["account_id"] = account(boris)
    duplicate = await api.patch(path, headers=headers, json={**edit, "expected_version": 3})
    assert duplicate.status_code == 422 and duplicate.json()["code"] == "invalid_mentions"


async def test_blocks_allow_only_own_removal_and_reaction_withdrawal(
    api: AsyncClient, users: tuple[Session, Session], admin: Session
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    peer = await open_direct(api, boris, alice)
    sent = await send(api, alice, chat, command("Личное сообщение"))
    path = f"messages/{sent['message_id']}"
    reaction = f"{path}/reactions/clap"
    author = membership(alice, chat)
    reader = membership(boris, peer)
    outsider = membership(admin, chat)
    edit = {"text": "Новая версия", "expected_version": 1}
    for denied in (
        await api.patch(path, headers=outsider, json=edit),
        await api.delete(path, headers=outsider),
        await api.put(reaction, headers=outsider),
    ):
        assert denied.status_code == 404
    assert (await api.delete(path, headers=reader)).status_code == 403
    assert (await api.put(reaction, headers=reader)).status_code == 200
    assert (await api.put(f"blocks/{account(boris)}", headers=auth(alice))).status_code == 204
    for denied in (
        await api.patch(path, headers=author, json=edit),
        await api.put(f"{path}/reactions/thanks", headers=reader),
        await api.put(f"{path}/reactions/fire", headers=author),
    ):
        assert denied.status_code == 403 and denied.json()["code"] == "blocked"
    [visible] = await items(api, alice, f"chats/{chat['chat_id']}/messages")
    assert not visible["can_edit"] and visible["can_delete"]
    removed = await api.delete(reaction, headers=reader)
    assert removed.raise_for_status().json()["reactions"] == []
    assert (await api.delete(path, headers=author)).raise_for_status().json()["deleted_at"]


async def test_moderation_uses_current_roles_and_never_grants_authorship(
    api: AsyncClient, users: tuple[Session, Session], admin: Session, engine: AsyncEngine
) -> None:
    alice, boris = users
    chat = await group(api, alice)
    peer = await join(api, alice, chat, boris)
    moderator = await join(api, alice, chat, admin)
    base = f"chats/{chat['chat_id']}"
    owner = membership(alice, chat)
    reader = membership(admin, moderator)
    sender = membership(boris, peer)
    first = await send(api, boris, peer, command("Первое"))
    second = await send(api, boris, peer, command("Второе"))
    first_path = f"messages/{first['message_id']}"
    second_path = f"messages/{second['message_id']}"
    for actor in (admin, boris):
        granted = await api.patch(
            f"{base}/members/{account(actor)}", headers=owner, json={"role": "admin"}
        )
        assert granted.status_code == 204
    [theirs, _] = await items(api, admin, f"{base}/messages")
    assert not theirs["can_delete"] and not theirs["can_edit"]
    for headers in (reader, owner):
        denied = await api.patch(
            first_path, headers=headers, json={"text": "Не моё", "expected_version": 1}
        )
        assert denied.status_code == 403
    assert (await api.delete(first_path, headers=reader)).status_code == 403
    assert (await api.delete(first_path, headers=owner)).status_code == 200
    assert (await api.post(f"{base}/leave", headers=sender)).status_code == 204
    [_, moderatable] = await items(api, admin, f"{base}/messages")
    assert moderatable["can_delete"] and not moderatable["can_edit"]
    assert (await api.delete(second_path, headers=reader)).status_code == 200
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT deleted_by, deleted_membership_id FROM messages WHERE chat_id=:chat ORDER BY created_seq"
            ),
            {"chat": UUID(chat["chat_id"])},
        )
        assert rows.all() == [
            (UUID(account(alice)), UUID(chat["membership_id"])),
            (UUID(account(admin)), UUID(moderator["membership_id"])),
        ]


async def test_rejoined_author_can_edit_old_message_only_under_current_membership(
    api: AsyncClient, users: tuple[Session, Session]
) -> None:
    alice, boris = users
    chat = await group(api, alice)
    peer = await join(api, alice, chat, boris)
    old = membership(boris, peer)
    sent = await send(api, boris, peer, command("До выхода"))
    path = f"messages/{sent['message_id']}"
    reaction = f"{path}/reactions/wow"
    assert (await api.put(reaction, headers=old)).status_code == 200
    assert (await api.post(f"chats/{chat['chat_id']}/leave", headers=old)).status_code == 204
    edit = {"text": "После возвращения", "expected_version": 1}
    assert (await api.patch(path, headers=old, json=edit)).status_code == 404
    current = await join(api, alice, chat, boris)
    for denied in (
        await api.patch(path, headers=old, json=edit),
        await api.delete(path, headers=old),
        await api.put(reaction, headers=old),
        await api.delete(reaction, headers=old),
    ):
        assert denied.status_code == 409 and denied.json()["code"] == "stale_membership"
    changed = await api.patch(path, headers=membership(boris, current), json=edit)
    assert changed.raise_for_status().json()["reactions"] == [
        {"emoji_id": "wow", "count": 1, "mine": True}
    ]
    assert changed.json()["content_version"] == 2

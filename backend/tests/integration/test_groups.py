"""Group membership, invitations and personal chat settings across HTTP and WebSocket."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response
from sqlalchemy import insert, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from simplechat.bootstrap.maintenance import purge_closed_group
from simplechat.conversations.infrastructure.persistence.models import MembershipRow
from simplechat.identity.infrastructure.persistence.models import AccountRow, ProfileRow
from tests.integration import test_api
from tests.integration.stack import Cluster
from tests.integration.test_api import Session, auth, open_direct, send_for_read
from tests.socket_client import web_socket

pytestmark = pytest.mark.integration
api = test_api.api
admin = test_api.admin
users = test_api.users
alice_other_device = test_api.alice_other_device
Chat = dict[str, Any]


def account(user: Session) -> str:
    return user["profile"]["account_id"]


def membership(user: Session, chat: Chat) -> dict[str, str]:
    return {**auth(user), "X-Membership-Id": chat["membership_id"]}


async def items(api: AsyncClient, user: Session, path: str = "chats") -> list[dict[str, Any]]:
    return (await api.get(path, headers=auth(user))).raise_for_status().json()["items"]


async def group(api: AsyncClient, user: Session) -> Chat:
    response = await api.post(
        "chats/group", headers=auth(user), json={"title": "Семья", "description": "Новости"}
    )
    return response.raise_for_status().json()


async def offer(
    api: AsyncClient, sender: Session, chat: Chat, recipient: Session
) -> dict[str, Any]:
    response = await api.post(
        f"chats/{chat['chat_id']}/invites",
        headers=membership(sender, chat),
        json={"account_id": account(recipient)},
    )
    return response.raise_for_status().json()


async def accept(api: AsyncClient, recipient: Session, invitation: dict[str, Any]) -> Response:
    return await api.post(
        f"group-invites/{invitation['invite_id']}/accept", headers=auth(recipient)
    )


async def join(api: AsyncClient, owner: Session, chat: Chat, recipient: Session) -> Chat:
    invite = await offer(api, owner, chat, recipient)
    return (await accept(api, recipient, invite)).raise_for_status().json()


async def test_invitation_grants_history_only_on_consent_and_starts_at_last_message(
    api: AsyncClient, users: tuple[Session, Session], admin: Session
) -> None:
    alice, boris = users
    chat = await group(api, alice)
    assert chat["kind"] == "group" and chat["role"] == "owner" and chat["members_count"] == 1
    assert chat["peer"] is None and chat["description"] == "Новости"
    base = f"chats/{chat['chat_id']}"
    old_positions = [await send_for_read(api, alice, chat) for _ in range(119)]
    before = datetime.now(UTC)
    invitation = await offer(api, alice, chat, boris)
    issued = datetime.fromisoformat(invitation["expires_at"]) - timedelta(days=7)
    assert before <= issued <= datetime.now(UTC)
    assert await offer(api, alice, chat, boris) == invitation
    assert invitation["title"] == chat["title"]
    assert invitation["inviter"] == alice["profile"] and invitation["recipient"] == boris["profile"]
    assert await items(api, boris, "group-invites") == [invitation]
    assert await items(api, boris) == []
    assert await items(api, admin, "group-invites") == []
    assert (await accept(api, admin, invitation)).status_code == 404
    for path in ("members", "messages", "events?after=0"):
        assert (await api.get(f"{base}/{path}", headers=auth(boris))).status_code == 404

    last = await send_for_read(api, alice, chat)
    renamed = await api.patch(base, json={"title": "Друзья"}, headers=membership(alice, chat))
    assert renamed.status_code == 204
    joined = (await accept(api, boris, invitation)).raise_for_status().json()
    retry = (await accept(api, boris, invitation)).raise_for_status().json()
    assert retry["membership_id"] == joined["membership_id"] != chat["membership_id"]
    assert joined["members_count"] == 2 and joined["role"] == "member"
    assert joined["last_read_seq"] == last and joined["unread_count"] == 0
    assert int(joined["last_event_seq"]) > int(last)
    assert await items(api, boris, "group-invites") == []
    latest_page = await items(api, boris, f"{base}/messages?limit=100")
    assert len(latest_page) == 100
    older_page = await items(api, boris, f"{base}/messages?before={latest_page[0]['created_seq']}")
    history = older_page + latest_page
    assert [row["created_seq"] for row in history] == [*old_positions, last]
    assert all(row["author"] == alice["profile"] for row in history)
    assert all("client_message_id" not in row for row in history)

    await send_for_read(api, boris, joined)
    await send_for_read(api, alice, chat)
    [latest] = await items(api, boris)
    assert latest["title"] == "Друзья" and latest["unread_count"] == 1
    changes = (
        (await api.get(f"{base}/events?after={last}", headers=auth(boris)))
        .raise_for_status()
        .json()
    )
    assert [row["author"] for row in changes["messages"]] == [boris["profile"], alice["profile"]]
    assert [event["kind"] for event in changes["events"]] == [
        "chat.updated",
        "membership.changed",
        "message.created",
        "message.created",
    ]
    assert [int(event["seq"]) for event in changes["events"]] == list(
        range(int(last) + 1, int(latest["last_event_seq"]) + 1)
    )


async def test_removal_revokes_socket_and_history_and_rejoin_requires_a_new_membership(
    api: AsyncClient, users: tuple[Session, Session], app: FastAPI
) -> None:
    alice, boris = users
    direct = await open_direct(api, alice, boris)
    chat = await group(api, alice)
    base = f"chats/{chat['chat_id']}"
    invitation = await offer(api, alice, chat, boris)
    joined = (await accept(api, boris, invitation)).raise_for_status().json()
    old = membership(boris, joined)
    command = {"kind": "text", "text": "Я здесь", "client_message_id": str(uuid4())}
    sent = (await api.post(f"{base}/messages", headers=old, json=command)).raise_for_status().json()
    ticket = (await api.post("sessions/ws-tickets", headers=auth(boris))).json()["ticket"]
    async with web_socket(app, ticket) as events:
        assert json.loads((await events.get())["text"])["type"] == "ready"
        removed = await api.delete(
            f"{base}/members/{account(boris)}", headers=membership(alice, chat)
        )
        assert removed.status_code == 204
        assert json.loads((await events.get())["text"]) == {"type": "user.changed", "v": 1}
        last = await send_for_read(api, alice, chat)
        # A later commit in a visible chat is a barrier for the unrelated private notification.
        await send_for_read(api, alice, direct)
        assert json.loads((await events.get())["text"])["chat_id"] == direct["chat_id"]
    assert [row["chat_id"] for row in await items(api, boris)] == [direct["chat_id"]]
    for path in ("members", "messages", "events?after=0"):
        assert (await api.get(f"{base}/{path}", headers=auth(boris))).status_code == 404
    assert (await api.post(f"{base}/messages", headers=old, json=command)).status_code == 404
    assert (await accept(api, boris, invitation)).status_code == 404
    current = await join(api, alice, chat, boris)
    assert current["membership_id"] != joined["membership_id"]
    assert current["last_read_seq"] == last and current["unread_count"] == 0
    read = {"membership_id": joined["membership_id"], "last_read_seq": last}
    for denied in (
        await api.put(f"{base}/read", headers=auth(boris), json=read),
        await api.post(f"{base}/messages", headers=old, json=command),
        await api.patch(f"{base}/preferences", headers=old, json={"muted": True}),
        await api.post(f"{base}/leave", headers=old),
    ):
        assert denied.status_code == 409 and denied.json()["code"] == "stale_membership"
    history = await items(api, boris, f"{base}/messages")
    assert history[0] == sent and history[1]["created_seq"] == last


async def test_invites_expire_and_cannot_be_reused_after_decline_or_revocation(
    api: AsyncClient, users: tuple[Session, Session], engine: AsyncEngine
) -> None:
    alice, boris = users
    chat = await group(api, alice)
    first = await offer(api, alice, chat, boris)
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE group_invites SET expires_at = now() WHERE id = :id"),
            {"id": UUID(first["invite_id"])},
        )
    assert await items(api, boris, "group-invites") == []
    assert (await accept(api, boris, first)).status_code == 404
    second = await offer(api, alice, chat, boris)
    path = f"group-invites/{second['invite_id']}/decline"
    assert (await api.post(path, headers=auth(alice))).status_code == 404
    assert (await api.post(path, headers=auth(boris))).status_code == 204
    assert (await accept(api, boris, second)).status_code == 404
    third = await offer(api, alice, chat, boris)
    assert len({i["invite_id"] for i in [first, second, third]}) == 3
    base = f"chats/{chat['chat_id']}"
    info = (await api.get(f"{base}/members", headers=auth(alice))).raise_for_status().json()
    assert info["invites"] == [third]
    revoked = await api.delete(
        f"{base}/invites/{third['invite_id']}", headers=membership(alice, chat)
    )
    assert revoked.status_code == 204
    assert await items(api, boris, "group-invites") == []
    assert (await accept(api, boris, third)).status_code == 404


async def test_queued_send_rechecks_membership_after_chat_lock(
    api: AsyncClient, users: tuple[Session, Session], engine: AsyncEngine
) -> None:
    alice, boris = users
    chat = await group(api, alice)
    joined = await join(api, alice, chat, boris)
    path = f"chats/{chat['chat_id']}/messages"
    # Pause an exclusion after locking the chat. Wait for PostgreSQL to confirm the
    # sender is blocked, then commit the removal while the send is already in flight.
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        async with engine.begin() as writer:
            await writer.execute(
                text("SELECT id FROM chats WHERE id = :id FOR UPDATE"),
                {"id": UUID(chat["chat_id"])},
            )
            queued = tasks.create_task(
                api.post(
                    path,
                    headers=membership(boris, joined),
                    json={"kind": "text", "text": "В очереди", "client_message_id": str(uuid4())},
                )
            )
            blocked = text(
                "SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted "
                "AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
            )
            while not await writer.scalar(blocked):
                assert not queued.done(), "Send did not wait for the group write lock"
                await asyncio.sleep(0.01)
            await writer.execute(
                text("DELETE FROM memberships WHERE id = :id"),
                {"id": UUID(joined["membership_id"])},
            )
    assert queued.result().status_code == 404
    assert await items(api, alice, path) == []


async def test_member_roles_ownership_transfer_and_last_owner_closure(
    api: AsyncClient, users: tuple[Session, Session], admin: Session, engine: AsyncEngine
) -> None:
    alice, boris = users
    chat = await group(api, alice)
    await send_for_read(api, alice, chat)
    bob = await join(api, alice, chat, boris)
    base = f"chats/{chat['chat_id']}"
    owner = membership(alice, chat)
    member = membership(boris, bob)
    target = f"{base}/members/{account(boris)}"
    successor = {"account_id": account(boris)}
    assert (await api.post(f"{base}/leave", headers=owner)).status_code == 409
    assert (await api.post(f"{base}/close", headers=owner)).status_code == 409
    for denied in (
        await api.patch(base, headers=member, json={"title": "Чужие изменения"}),
        await api.patch(target, headers=member, json={"role": "admin"}),
        await api.post(f"{base}/invites", headers=member, json={"account_id": account(admin)}),
        await api.post(f"{base}/transfer-ownership", headers=member, json=successor),
    ):
        assert denied.status_code == 403
    assert (await api.patch(target, headers=owner, json={"role": "admin"})).status_code == 204
    assert (await api.patch(base, headers=member, json={"title": "Новости"})).status_code == 204
    pending = await offer(api, boris, bob, admin)
    assert (await api.patch(target, headers=owner, json={"role": "member"})).status_code == 204
    assert (await api.patch(target, headers=owner, json={"role": "admin"})).status_code == 204
    assert (await accept(api, admin, pending)).status_code == 404

    third = await join(api, boris, bob, admin)
    assert third["role"] == "member"
    third_path = f"{base}/members/{account(admin)}"
    assert (await api.patch(third_path, headers=member, json={"role": "admin"})).status_code == 403
    assert (await api.patch(third_path, headers=owner, json={"role": "admin"})).status_code == 204
    assert (await api.delete(third_path, headers=member)).status_code == 403
    assert (await api.patch(third_path, headers=owner, json={"role": "member"})).status_code == 204
    assert (await api.delete(third_path, headers=member)).status_code == 204
    transfer = await api.post(f"{base}/transfer-ownership", headers=owner, json=successor)
    assert transfer.status_code == 204
    members = await items(api, boris, f"{base}/members")
    assert {row["account_id"]: row["role"] for row in members} == {
        account(alice): "admin",
        account(boris): "owner",
    }
    assert (await api.delete(target, headers=owner)).status_code == 403
    assert (await api.post(f"{base}/leave", headers=owner)).status_code == 204
    pending = await offer(api, boris, bob, alice)
    assert (await api.post(f"{base}/close", headers=member)).status_code == 204
    assert await items(api, boris) == [] and await items(api, alice, "group-invites") == []
    assert (await accept(api, alice, pending)).status_code == 404
    assert (await api.get(f"{base}/messages", headers=auth(boris))).status_code == 404
    async with AsyncSession(engine) as session, session.begin():
        await purge_closed_group(session)
        assert not await session.scalar(
            text("select exists(select from chats where id=:id)"), {"id": UUID(chat["chat_id"])}
        )


async def test_final_group_slot_is_atomic_and_full_group_does_not_consume_invite(
    api: AsyncClient,
    users: tuple[Session, Session],
    admin: Session,
    engine: AsyncEngine,
    cluster: Cluster,
) -> None:
    alice, boris = users
    chat = await group(api, alice)
    applicants = (boris, admin)
    invites = [await offer(api, alice, chat, person) for person in applicants]
    # Populate the isolated database in bulk without issuing 198 dummy passwords or sessions.
    ids = [uuid4() for _ in range(198)]
    now = datetime.now(UTC)
    async with cluster.engines["identity"].begin() as conn:
        await conn.execute(
            insert(AccountRow),
            [{"id": uid, "login": uid.hex, "created_at": now} for uid in ids],
        )
        await conn.execute(
            insert(ProfileRow),
            [{"account_id": uid, "username": uid.hex, "display_name": uid.hex} for uid in ids],
        )
    async with engine.begin() as conn:
        await conn.execute(
            insert(MembershipRow),
            [
                {
                    "id": uuid4(),
                    "account_id": uid,
                    "chat_id": UUID(chat["chat_id"]),
                    "opened_at": now,
                }
                for uid in ids
            ],
        )
    results = await asyncio.gather(
        *(accept(api, who, inv) for who, inv in zip(applicants, invites, strict=True))
    )
    assert sorted(result.status_code for result in results) == [200, 409]
    winner = next(i for i, result in enumerate(results) if result.is_success)
    loser = 1 - winner
    assert results[loser].json()["code"] == "group_full"
    assert await items(api, applicants[loser], "group-invites") == [invites[loser]]
    base = f"chats/{chat['chat_id']}"
    assert len(await items(api, alice, f"{base}/members")) == 200
    left = await api.post(
        f"{base}/leave", headers=membership(applicants[winner], results[winner].json())
    )
    assert left.status_code == 204
    retry = await accept(api, applicants[loser], invites[loser])
    assert retry.raise_for_status().json()["members_count"] == 200


async def test_either_block_ends_direct_contact_but_preserves_history_and_shared_groups(
    api: AsyncClient, users: tuple[Session, Session]
) -> None:
    alice, boris = users
    left = await open_direct(api, alice, boris)
    right = await open_direct(api, boris, alice)
    await send_for_read(api, alice, left)
    shared = await group(api, alice)
    joined = await join(api, alice, shared, boris)
    private = await group(api, alice)
    invitation = await offer(api, alice, private, boris)
    block = f"blocks/{account(alice)}"
    reverse = f"blocks/{account(boris)}"
    assert (await api.put(block, headers=auth(boris))).status_code == 204
    assert await items(api, boris, "blocks") == [alice["profile"]]
    assert await items(api, alice, "blocks") == []
    assert await items(api, boris, "group-invites") == []
    denied = await api.post(
        f"chats/{private['chat_id']}/invites",
        headers=membership(alice, private),
        json={"account_id": account(boris)},
    )
    assert denied.status_code == 403 and denied.json()["code"] == "blocked"
    path = f"chats/{left['chat_id']}/messages"
    for actor, peer, chat in ((alice, boris, left), (boris, alice, right)):
        direct = next(row for row in await items(api, actor) if row["kind"] == "direct")
        assert direct["blocked"] and direct["blocked_by_me"] == (actor == boris)
        assert len(await items(api, actor, path)) == 1
        denied = await api.post(
            "chats/direct", headers=auth(actor), json={"account_id": account(peer)}
        )
        assert denied.status_code == 403
        denied = await api.post(
            path,
            headers=membership(actor, chat),
            json={"kind": "text", "text": "Нет", "client_message_id": str(uuid4())},
        )
        assert denied.status_code == 403 and denied.json()["code"] == "blocked"
    await send_for_read(api, boris, joined)
    await send_for_read(api, alice, shared)
    assert (await api.put(reverse, headers=auth(alice))).status_code == 204
    assert (await api.delete(block, headers=auth(boris))).status_code == 204
    direct = next(row for row in await items(api, boris) if row["kind"] == "direct")
    assert direct["blocked"] and not direct["blocked_by_me"]
    assert (await api.delete(reverse, headers=auth(alice))).status_code == 204
    assert (await accept(api, boris, invitation)).status_code == 404
    assert await send_for_read(api, boris, right) == "2"


async def test_preferences_follow_account_across_devices_and_hide_only_direct_chats(
    api: AsyncClient, users: tuple[Session, Session], alice_other_device: Session
) -> None:
    alice, boris = users
    direct = await open_direct(api, alice, boris)
    peer = await open_direct(api, boris, alice)
    chat = await group(api, alice)
    await join(api, alice, chat, boris)

    async def patch(target: Chat, **values: bool) -> Response:
        return await api.patch(
            f"chats/{target['chat_id']}/preferences", headers=membership(alice, target), json=values
        )

    assert (await patch(chat, hidden=True)).status_code == 422
    assert (await patch(chat, pinned=True)).status_code == 204
    assert (await patch(direct, pinned=True, muted=True)).status_code == 204
    await send_for_read(api, alice, chat)
    [top, second] = await items(api, alice_other_device)
    assert top["kind"] == "direct" and top["muted"] and top["pinned_at"] > second["pinned_at"]
    assert all(not row["muted"] and row["pinned_at"] is None for row in await items(api, boris))
    assert (await patch(direct, archived=True)).status_code == 204
    await send_for_read(api, boris, peer)
    [top, archived] = await items(api, alice_other_device)
    assert top["kind"] == "group"
    assert archived["archived"] and archived["muted"] and archived["pinned_at"] is None
    assert archived["unread_count"] == 1
    assert (await patch(direct, hidden=True)).status_code == 204
    [_, hidden] = await items(api, alice)
    assert hidden["hidden"] and not hidden["archived"]
    opened = await open_direct(api, alice, boris)
    assert opened["chat_id"] == direct["chat_id"] and not opened["hidden"]
    assert (await patch(direct, hidden=True)).status_code == 204
    await send_for_read(api, boris, peer)
    [_, visible] = await items(api, alice_other_device)
    assert not visible["hidden"] and visible["unread_count"] == 2 and visible["muted"]

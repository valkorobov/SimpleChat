"""First reads belong to authors. A membership's unread cursor remains private."""

import asyncio
import json
from uuid import UUID

import pytest
from alembic import command as migrations
from alembic.config import Config
from fastapi import FastAPI
from httpx import AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from simplechat.bootstrap.journal import ServiceJournal
from simplechat.bootstrap.maintenance import purge_closed_group
from tests.integration import test_api
from tests.integration.test_api import Session, auth, open_direct, send_for_read
from tests.integration.test_groups import Chat, account, group, items, join, membership
from tests.integration.test_message_actions import command, send
from tests.socket_client import web_socket

pytestmark = pytest.mark.integration
api = test_api.api
admin = test_api.admin
users = test_api.users
alice_other_device = test_api.alice_other_device


async def read(api: AsyncClient, user: Session, chat: Chat, seq: str) -> Response:
    return await api.put(
        f"chats/{chat['chat_id']}/read",
        headers=auth(user),
        json={"membership_id": chat["membership_id"], "last_read_seq": seq},
    )


async def receipts(api: AsyncClient, user: Session) -> list[dict[str, str]]:
    [chat] = await items(api, user)
    return chat["read_receipts"]


async def test_upgrade_preserves_private_cursors_without_publishing_old_reads(
    api: AsyncClient,
    users: tuple[Session, Session],
    engine: AsyncEngine,
    legacy_engine: AsyncEngine,
    alembic_config: Config,
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    peer = await open_direct(api, boris, alice)
    old = await send_for_read(api, alice, chat)

    def upgrade(connection: Connection) -> int:
        alembic_config.attributes["connection"] = connection
        migrations.downgrade(alembic_config, "0012")
        # Exercise the historical cursor migration independently from the live Chat schema.
        actor = UUID(boris["profile"]["account_id"])
        room = UUID(chat["chat_id"])
        member = UUID(peer["membership_id"])
        connection.execute(
            text("INSERT INTO accounts(id,login,created_at) VALUES (:id,'test_user',now())"),
            {"id": actor},
        )
        connection.execute(
            text(
                "INSERT INTO chats(id,kind,last_event_seq,created_at) VALUES (:room,'direct',:seq,now())"
            ),
            {"room": room, "seq": int(old)},
        )
        connection.execute(
            text(
                "INSERT INTO memberships(id,account_id,chat_id,last_read_seq) VALUES (:member,:actor,:room,:seq)"
            ),
            {"member": member, "actor": actor, "room": room, "seq": int(old)},
        )
        migrations.upgrade(alembic_config, "head")
        assert connection.scalar(text("SELECT count(*) FROM read_receipts")) == 0
        return connection.scalar(
            text("SELECT last_read_seq FROM memberships WHERE id=:member"), {"member": member}
        )

    async with legacy_engine.begin() as connection:
        recovered = await connection.run_sync(upgrade)
    assert recovered == int(old)
    async with engine.begin() as connection:
        await connection.execute(
            text("UPDATE memberships SET last_read_seq=:seq WHERE id=:member"),
            {"seq": recovered, "member": UUID(peer["membership_id"])},
        )
    assert (await items(api, boris))[0]["last_read_seq"] == old
    assert await receipts(api, alice) == []
    new = await send_for_read(api, alice, chat)
    assert (await read(api, boris, peer, new)).is_success
    assert await receipts(api, alice) == [{"after_seq": old, "through_seq": new}]


async def test_group_notifies_only_author_and_only_on_first_read(
    app: FastAPI,
    api: AsyncClient,
    users: tuple[Session, Session],
    admin: Session,
    alice_other_device: Session,
) -> None:
    alice, boris = users
    chat = await group(api, alice)
    old = await send_for_read(api, alice, chat)
    b = await join(api, alice, chat, boris)
    c = await join(api, alice, chat, admin)
    seq = await send_for_read(api, alice, chat)
    assert (await read(api, alice_other_device, chat, seq)).is_success
    assert (await read(api, boris, b, old)).is_success
    assert await receipts(api, alice) == []

    async def ticket(user: Session) -> str:
        response = await api.post("sessions/ws-tickets", headers=auth(user))
        return response.raise_for_status().json()["ticket"]

    async with (
        web_socket(app, await ticket(alice)) as primary,
        web_socket(app, await ticket(alice_other_device)) as secondary,
        web_socket(app, await ticket(admin)) as bystander,
    ):
        for socket in (primary, secondary, bystander):
            assert json.loads((await socket.get())["text"]) == {"v": 1, "type": "ready"}
        assert (await read(api, boris, b, seq)).is_success
        change = {"v": 1, "type": "user.changed"}
        for socket in (primary, secondary):
            assert json.loads((await socket.get())["text"]) == change
        expected = [{"after_seq": old, "through_seq": seq}]
        assert await receipts(api, alice) == await receipts(api, alice_other_device) == expected
        assert await receipts(api, boris) == await receipts(api, admin) == []
        assert (await items(api, admin))[0]["unread_count"] == 1
        # An ordered barrier proves the bystander received no personal hint.
        following = await send_for_read(api, alice, chat)
        for socket in (primary, secondary, bystander):
            assert json.loads((await socket.get())["text"])["last_event_seq"] == following
        assert (await read(api, admin, c, seq)).is_success
        assert json.loads((await bystander.get())["text"]) == change
        barrier = await send_for_read(api, boris, b)
        for socket in (primary, secondary, bystander):
            assert json.loads((await socket.get())["text"])["last_event_seq"] == barrier
        assert await receipts(api, alice) == expected


async def test_group_keeps_first_read_across_departures_and_does_not_fill_rejoin_gaps(
    api: AsyncClient, users: tuple[Session, Session], admin: Session, engine: AsyncEngine
) -> None:
    alice, boris = users
    chat = await group(api, alice)
    base = f"chats/{chat['chat_id']}"
    owner = membership(alice, chat)
    initial = await join(api, alice, chat, boris)
    first = await send_for_read(api, alice, chat)
    assert (await read(api, boris, initial, first)).is_success
    remove = f"{base}/members/{account(boris)}"
    assert (await api.delete(remove, headers=owner)).is_success
    gap = await send_for_read(api, alice, chat)
    assert (await read(api, boris, initial, gap)).status_code == 404
    current = await join(api, alice, chat, boris)
    third = await join(api, alice, chat, admin)
    last = await send_for_read(api, alice, chat)
    reply = await send_for_read(api, admin, third)
    assert (await read(api, boris, initial, last)).status_code == 409
    assert await receipts(api, alice) == [{"after_seq": "0", "through_seq": first}]
    results = await asyncio.gather(read(api, boris, current, reply), read(api, admin, third, reply))
    assert all(r.is_success for r in results)
    assert await receipts(api, alice) == [
        {"after_seq": "0", "through_seq": first},
        {"after_seq": gap, "through_seq": last},
    ]
    assert await receipts(api, admin) == [{"after_seq": "0", "through_seq": reply}]
    assert await receipts(api, boris) == []
    assert (await api.delete(remove, headers=owner)).is_success
    assert (await api.delete(f"{base}/members/{account(admin)}", headers=owner)).is_success
    assert (await api.post(f"{base}/close", headers=owner)).is_success
    async with AsyncSession(engine) as session, session.begin():
        assert await purge_closed_group(session)
        assert await session.scalar(text("SELECT count(*) FROM read_receipts")) == 0


async def test_blocked_reads_clear_badges_but_never_publish_the_skipped_messages(
    api: AsyncClient, users: tuple[Session, Session]
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    peer = await open_direct(api, boris, alice)
    first = await send_for_read(api, alice, chat)
    assert (await read(api, boris, peer, first)).is_success
    hidden = await send_for_read(api, alice, chat)
    block = f"blocks/{account(alice)}"
    assert (await api.put(block, headers=auth(boris))).is_success
    assert (await read(api, boris, peer, hidden)).raise_for_status().json()["unread_count"] == 0
    assert (await api.delete(block, headers=auth(boris))).is_success
    assert await receipts(api, alice) == [{"after_seq": "0", "through_seq": first}]
    last = await send_for_read(api, alice, chat)
    assert (await read(api, boris, peer, last)).is_success
    assert (await open_direct(api, alice, boris))["read_receipts"] == [
        {"after_seq": "0", "through_seq": first},
        {"after_seq": hidden, "through_seq": last},
    ]


async def test_receipt_is_keyed_by_creation_not_edit_reaction_or_tombstone(
    api: AsyncClient, users: tuple[Session, Session]
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    peer = await open_direct(api, boris, alice)
    author = membership(alice, chat)
    original = await send(api, alice, chat, command("Первое"))
    path = f"messages/{original['message_id']}"
    edited = await api.patch(path, headers=author, json={"text": "Правка", "expected_version": 1})
    assert (await api.put(path + "/reactions/like", headers=membership(boris, peer))).is_success
    assert (await read(api, boris, peer, edited.json()["updated_seq"])).status_code == 422
    assert await receipts(api, alice) == []
    assert (await read(api, boris, peer, original["created_seq"])).is_success
    expected = [{"after_seq": "0", "through_seq": original["created_seq"]}]
    assert await receipts(api, alice) == expected
    gone = await send(api, alice, chat, command("Удалить"))
    assert (await api.delete(f"messages/{gone['message_id']}", headers=author)).is_success
    assert (await read(api, boris, peer, gone["created_seq"])).is_success
    assert await receipts(api, alice) == expected


async def test_reading_past_deleted_messages_cannot_disclose_another_read(
    api: AsyncClient, users: tuple[Session, Session], admin: Session
) -> None:
    alice, boris = users
    chat = await group(api, alice)
    b = await join(api, alice, chat, boris)
    c = await join(api, alice, chat, admin)
    owner = membership(alice, chat)
    leading = await send(api, alice, chat, command("Удалить в начале"))
    first = await send_for_read(api, alice, chat)
    between = await send(api, alice, chat, command("Удалить в середине"))
    last = await send_for_read(api, alice, chat)
    for msg in (leading, between):
        assert (await api.delete(f"messages/{msg['message_id']}", headers=owner)).is_success
    # One device advances in small steps, the other reads the whole screen.
    for seq in (leading["created_seq"], first, between["created_seq"], last):
        assert (await read(api, boris, b, seq)).is_success
    expected = [
        {"after_seq": leading["created_seq"], "through_seq": first},
        {"after_seq": between["created_seq"], "through_seq": last},
    ]
    assert await receipts(api, alice) == expected
    assert (await read(api, admin, c, last)).is_success
    assert await receipts(api, alice) == expected


async def test_failed_notification_rolls_back_both_cursor_and_receipt(
    api: AsyncClient,
    users: tuple[Session, Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    peer = await open_direct(api, boris, alice)
    first = await send_for_read(api, alice, chat)
    original = ServiceJournal.users_changed

    async def fail(journal: ServiceJournal, ids: set[UUID]) -> None:
        await original(journal, ids)
        raise RuntimeError("forced rollback")

    with monkeypatch.context() as patch:
        patch.setattr(ServiceJournal, "users_changed", fail)
        with pytest.raises(RuntimeError, match="forced rollback"):
            await read(api, boris, peer, first)
    assert await receipts(api, alice) == []
    [unchanged] = await items(api, boris)
    assert unchanged["last_read_seq"] == "0" and unchanged["unread_count"] == 1
    assert (await read(api, boris, peer, first)).is_success
    assert await receipts(api, alice) == [{"after_seq": "0", "through_seq": first}]

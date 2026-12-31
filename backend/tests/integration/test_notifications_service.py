"""Chat emits content-free push commands. Identity and Chat authorize live projections."""

from uuid import uuid4

import pytest
from sqlalchemy import text

from simplechat.bootstrap import transport
from tests.integration import test_api
from tests.integration.test_api import auth, open_direct
from tests.integration.test_groups import account, group, join, membership
from tests.integration.test_message_actions import command, send

pytestmark = pytest.mark.integration
api = test_api.api
admin = test_api.admin
users = test_api.users


async def test_chat_command(app, api, users):
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    peer = await open_direct(api, boris, alice)
    body = command("Private message")
    before = len(app.broker.push_commands)
    sent = await send(api, alice, chat, body)
    repeated = await api.post(
        f"chats/{chat['chat_id']}/messages", headers=membership(alice, chat), json=body
    )
    assert repeated.status_code == 200
    path = f"messages/{sent['message_id']}"
    (
        await api.patch(
            path, headers=membership(alice, chat), json={"text": "edited", "expected_version": 1}
        )
    ).raise_for_status()
    (await api.put(path + "/reactions/heart", headers=membership(boris, peer))).raise_for_status()
    [push] = app.broker.push_commands[before:]
    assert push.kind == "push.message"
    assert str(push.key) == account(boris)
    assert push.payload == {
        "message_id": sent["message_id"],
        "membership_id": peer["membership_id"],
    }


@pytest.mark.parametrize("change", ["mute", "delete", "read", "block", "rejoin"])
async def test_last_moment_recheck(api, users, change):
    alice, boris = users
    if change == "rejoin":
        chat = await group(api, alice)
        peer = await join(api, alice, chat, boris)
    else:
        chat = await open_direct(api, alice, boris)
        peer = await open_direct(api, boris, alice)
    sent = await send(api, alice, chat, command("message"))
    body = {
        "account_id": account(boris),
        "membership_id": peer["membership_id"],
        "message_id": sent["message_id"],
    }
    fetch = "/internal/push/message"
    assert await transport.post("chat", fetch, body) == {
        "chat_id": chat["chat_id"],
        "content": None,
    }
    assert await transport.post("chat", fetch, body | {"account_id": account(alice)}) is None
    base = f"chats/{chat['chat_id']}"
    if change == "mute":
        (
            await api.patch(
                base + "/preferences", headers=membership(boris, peer), json={"muted": True}
            )
        ).raise_for_status()
    elif change == "delete":
        (
            await api.delete(f"messages/{sent['message_id']}", headers=membership(alice, chat))
        ).raise_for_status()
    elif change == "read":
        (
            await api.put(
                base + "/read",
                headers=auth(boris),
                json={
                    "membership_id": peer["membership_id"],
                    "last_read_seq": sent["created_seq"],
                },
            )
        ).raise_for_status()
    elif change == "block":
        (await api.put("blocks/" + account(alice), headers=auth(boris))).raise_for_status()
    else:
        (
            await api.delete(base + "/members/" + account(boris), headers=membership(alice, chat))
        ).raise_for_status()
        second = await join(api, alice, chat, boris)
        assert second["membership_id"] != peer["membership_id"]
    assert await transport.post("chat", fetch, body | {"detailed": True}) is None


@pytest.mark.parametrize("change", ["revoked", "expire"])
async def test_no_dormant_push_after_session_ends(api, users, identity_engine, change):
    _, user = users
    sid = user["session_id"]
    check = {"account_id": account(user), "session_id": sid}
    batch = {"sessions": [sid], "client": "ios"}
    assert await transport.post("identity", "/internal/push/session", check)
    assert not await transport.post(
        "identity", "/internal/push/session", check | {"account_id": str(uuid4())}
    )
    assert not await transport.post("identity", "/internal/push/inactive", batch)
    if change == "revoked":
        (await api.delete(f"sessions/{sid}", headers=auth(user))).raise_for_status()
    else:
        async with identity_engine.begin() as db:
            await db.execute(
                text(
                    "UPDATE sessions SET last_user_activity_at=now()-interval '2160 hours' WHERE id=:sid"
                ),
                {"sid": sid},
            )
    assert not await transport.post("identity", "/internal/push/session", check)
    assert await transport.post("identity", "/internal/push/inactive", batch) == [sid]

"""Only authorized, current and sanitized content can reach Go Notifications."""

from uuid import uuid4

import httpx
import pytest

from simplechat.bootstrap import transport
from tests.integration import test_api, test_media
from tests.integration.test_api import PASSWORD, Session
from tests.integration.test_approvals import require_device
from tests.integration.test_groups import account, group, join, membership
from tests.integration.test_message_actions import command, send
from tests.integration.test_message_replies import reply
from tests.integration.test_security import events, read

pytestmark = pytest.mark.integration
api = test_api.api
admin = test_api.admin
users = test_api.users
objects = test_media.objects


async def message(user, peer, sent, detailed=True):
    return await transport.post(
        "chat",
        "/internal/push/message",
        {
            "account_id": account(user),
            "membership_id": peer["membership_id"],
            "message_id": sent["message_id"],
            "detailed": detailed,
        },
    )


async def test_visible_and_hidden_projections_for_an_edited_reply(api, users):
    alice, boris = users
    owner = await group(api, boris)
    peer = await join(api, boris, owner, alice)
    original = await send(api, alice, peer, command("Private quote"))
    sent = await send(api, boris, owner, reply("Before edit", original))
    (
        await api.patch(
            f"messages/{sent['message_id']}",
            headers=membership(boris, owner),
            json={"text": "Встречаемся здесь https://map.test/?private=yes", "expected_version": 1},
        )
    ).raise_for_status()
    assert await message(alice, peer, sent, False) == {"chat_id": owner["chat_id"], "content": None}
    visible = await message(alice, peer, sent)
    assert visible["content"] == {
        "author": "Boris",
        "group_title": owner["title"],
        "kind": "text",
        "is_reply": True,
        "has_link": True,
        "text": "Встречаемся здесь",
    }


async def test_join_and_exclusion_route_to_observer_and_suppress_stale_alerts(
    app, api, users, admin
):
    alice, boris = users
    chat = await group(api, alice)
    observer = await join(api, alice, chat, admin)
    path = f"chats/{chat['chat_id']}/members/{account(boris)}"

    async def projection(cmd):
        assert cmd.payload["membership_id"] == observer["membership_id"]
        return await transport.post(
            "chat",
            "/internal/push/membership",
            {
                "account_id": account(admin),
                "detailed": True,
                **cmd.payload,
            },
        )

    def latest():
        return next(
            e
            for e in reversed(app.broker.push_commands)
            if e.kind == "push.membership" and str(e.key) == account(admin)
        )

    await join(api, alice, chat, boris)
    joined = latest()
    assert (await projection(joined))["content"]["action"] == "joined"
    (await api.delete(path, headers=membership(alice, chat))).raise_for_status()
    removed = latest()
    assert (await projection(removed))["content"]["action"] == "removed"
    assert await projection(joined) is None
    await join(api, alice, chat, boris)
    assert await projection(removed) is None


async def test_new_login_only_warns_prior_devices_even_when_new_session_reads_event(
    app, api, users
):
    alice, _ = users
    other = (
        (
            await api.post(
                "sessions",
                json={"login": "private_alice", "password": PASSWORD},
                headers={"X-Device-Name": "iPad", "X-Device-OS": "iPadOS 26"},
            )
        )
        .raise_for_status()
        .json()
    )
    [login] = (await events(api, other, important=True))["items"]
    (await read(api, other, login["id"])).raise_for_status()
    assert any(
        e.kind == "push.security"
        and str(e.key) == account(alice)
        and int(e.payload["security_event_id"]) == int(login["id"])
        for e in app.broker.push_commands
    )
    body = {
        "account_id": account(alice),
        "session_id": alice["session_id"],
        "client": "ios",
        "event_id": login["id"],
        "detailed": True,
    }
    path = "/internal/push/security"
    assert (
        await transport.post("identity", path, body | {"session_id": other["session_id"]}) is None
    )
    assert await transport.post("identity", path, body) == {
        "login": True,
        "content": {"device": "iPad"},
    }
    assert await transport.post("identity", path, body | {"detailed": False}) == {
        "login": True,
        "content": None,
    }


async def test_photo_reply_with_a_link_in_the_caption(
    objects,
    api: httpx.AsyncClient,
    users: tuple[Session, Session],
) -> None:
    alice, boris = users
    owner = await group(api, alice)
    peer = await join(api, alice, owner, boris)
    original = await send(api, boris, peer, command("Где встречаемся?"))
    grant = await test_media.upload(api, membership(alice, owner), owner, test_media.picture())
    sent = await send(
        api,
        alice,
        owner,
        {
            "client_message_id": str(uuid4()),
            "kind": "photo",
            "asset_id": grant["asset_id"],
            "caption": "У вокзала https://example.test/point?hidden=yes",
            "reply_to_message_id": original["message_id"],
        },
    )
    projection = await message(boris, peer, sent)
    assert projection["content"] == {
        "author": "Alice",
        "group_title": owner["title"],
        "kind": "photo",
        "is_reply": True,
        "has_link": True,
        "text": "У вокзала",
    }


async def test_web_login_only_exposes_recognized_browser_and_os(app, api, users):
    alice, _ = users
    headers = {
        "X-SimpleChat-Client": "web",
        "X-CSRF-Protection": "1",
        "Origin": "https://chat.test",
        "User-Agent": "Mozilla/5.0 (Macintosh) private-name Version/18.0 Safari/605.1.15",
    }
    (
        await api.post(
            "sessions", headers=headers, json={"login": "private_alice", "password": PASSWORD}
        )
    ).raise_for_status()
    event = next(e for e in reversed(app.broker.push_commands) if e.kind == "push.security")
    assert str(event.key) == account(alice)
    result = await transport.post(
        "identity",
        "/internal/push/security",
        {
            "account_id": account(alice),
            "session_id": alice["session_id"],
            "event_id": event.payload["security_event_id"],
            "detailed": True,
        },
    )
    assert result == {"login": True, "content": {"device": "Safari на macOS"}}


async def test_only_claiming_approved_session_sends_login_warning(app, api, users):
    alice, _ = users
    device = await require_device(api, alice)
    before = len(app.broker.push_commands)
    pending = (
        (await api.post("sessions", json={"login": "private_alice", "password": PASSWORD}))
        .raise_for_status()
        .json()
    )
    path = "approvals/" + pending["request_id"]
    options = (await api.post(path + "/options")).raise_for_status().json()
    (await api.post(path + "/approve", json=device.sign(options))).raise_for_status()

    async def lookup(cmd):
        assert cmd.kind == "push.security" and str(cmd.key) == account(alice)
        return await transport.post(
            "identity",
            "/internal/push/security",
            {
                "account_id": account(alice),
                "session_id": alice["session_id"],
                "event_id": cmd.payload["security_event_id"],
                "detailed": True,
            },
        )

    requested, approved = app.broker.push_commands[before:]
    for cmd in (requested, approved):
        assert await lookup(cmd) == {"login": False, "content": None}
    (await api.post(path + "/claim", json={"secret": pending["secret"]})).raise_for_status()
    [login] = app.broker.push_commands[before + 2 :]
    assert (await lookup(login))["login"]

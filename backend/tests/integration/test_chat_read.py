"""Parity of the restricted reader and the writer's rollback routes on the same commits."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from simplechat.bootstrap import directory, inbox, transport
from simplechat.media.infrastructure.persistence.models import AssetRow
from simplechat.shared.errors import AppError
from simplechat.sync.infrastructure.persistence.journal import PostgresChangeJournal
from tests.integration import test_api
from tests.integration.test_api import auth, open_direct
from tests.integration.test_forwarding import forward
from tests.integration.test_groups import account, group, join, membership
from tests.integration.test_message_actions import command, send
from tests.integration.test_message_replies import marker, reply

pytestmark = pytest.mark.integration
api = test_api.api
admin = test_api.admin
users = test_api.users


@pytest.fixture(autouse=True)
def pilot(monkeypatch, request):
    mode = getattr(request, "param", "v1")
    monkeypatch.setenv("SIMPLECHAT_CHAT_READ_OWNER", "chat-read")
    monkeypatch.setenv("SIMPLECHAT_INBOX_SNAPSHOT_OWNER", "chat-read")
    monkeypatch.setenv("SIMPLECHAT_INBOX_SNAPSHOT", mode)
    monkeypatch.setenv("SIMPLECHAT_FORWARDING", "1")
    monkeypatch.setenv("SIMPLECHAT_SAVED_MESSAGES", "1")
    return mode


@pytest.fixture
async def compare(app, api):
    # No activity header on these comparisons. Resolve the real session on both services.
    async with AsyncClient(
        transport=ASGITransport(app=app.apps["chat"]), base_url=api.base_url, headers=api.headers
    ) as writer:

        async def read(user, path, status=200, *, origins=None, chat=None):
            method = "POST" if origins else "GET"
            kwargs = {"headers": auth(user)}
            if origins:
                kwargs = {"headers": membership(user, chat), "json": {"message_ids": origins}}
            actual = await api.request(method, path, **kwargs)
            expected = await writer.request(method, path, **kwargs)
            assert actual.status_code == expected.status_code == status
            assert actual.json() == expected.json()
            return actual.json()

        yield read


async def test_committed_history_context_and_journal(api, users, admin, engine, compare):
    alice, bob = users
    chat = await open_direct(api, alice, bob)
    peer = await open_direct(api, bob, alice)
    base = f"chats/{chat['chat_id']}"
    history = base + "/messages"
    body = command("original")
    owner = membership(alice, chat)
    first = await send(api, alice, chat, body)
    replay = await api.post(history, headers=owner, json=body)
    assert replay.status_code == 200 and replay.json() == first
    message = "messages/" + first["message_id"]
    context = f"{base}/{message}/context"
    events = base + "/events?after=0"
    for user, member in ((alice, chat), (bob, peer)):
        page = await compare(user, history)
        around = await compare(user, context)
        delta = await compare(user, events)
        assert (
            page["membership_id"]
            == around["membership_id"]
            == delta["membership_id"]
            == member["membership_id"]
        )
        assert page["snapshot_seq"] == around["snapshot_seq"] == delta["next_after"] == "1"
        assert page["items"] == around["items"] == delta["messages"]
        [row] = page["items"]
        assert row["message_id"] == first["message_id"] and row["created_seq"] == "1"
        assert ("client_message_id" in row) == (user == alice)
        assert delta["events"] == [
            {"seq": "1", "kind": "message.created", "entity_id": first["message_id"]}
        ]
    for path in (history, context, events):
        await compare(admin, path, 404)

    second = await send(api, bob, peer, reply("reply", first))
    (
        await api.patch(message, headers=owner, json={"text": "edited", "expected_version": 1})
    ).raise_for_status()
    (await api.put(message + "/reactions/heart", headers=membership(bob, peer))).raise_for_status()
    latest = await compare(bob, history + "?limit=1")
    assert latest["has_more"] and latest["items"][0]["reply_to"]["text"] == "edited"
    [older] = (await compare(bob, history + "?before=" + second["created_seq"]))["items"]
    assert older["text"] == "edited" and older["reactions"][0]["count"] == 1
    removed = (await api.delete(message, headers=owner)).raise_for_status().json()
    assert (await compare(bob, context))["items"][1]["reply_to"] == marker(removed)
    assert (await compare(alice, base + "/events?after=4"))["messages"] == [removed]
    async with AsyncSession(engine) as session, session.begin():
        assert (
            await PostgresChangeJournal(session).cleanup(datetime.now(UTC) + timedelta(days=31))
            == 5
        )
    assert (await compare(bob, events, 410)) == {"code": "cursor_expired"}
    assert (await compare(bob, history))["snapshot_seq"] == "5"


async def test_forward_visibility_uses_current_membership(api, users, compare):
    alice, bob = users
    group_chat = await group(api, alice)
    base = "chats/" + group_chat["chat_id"]
    owner = membership(alice, group_chat)
    original = await send(api, alice, group_chat, command("from group"))
    direct = await open_direct(api, alice, bob)
    copy = await send(api, alice, direct, forward(group_chat, original))
    peer = await open_direct(api, bob, alice)
    saved = (await api.post("chats/saved", headers=auth(bob))).raise_for_status().json()
    note = await send(api, bob, saved, forward(peer, copy))
    path = f"chats/{saved['chat_id']}/messages"
    assert (await compare(bob, path))["items"] == [note]
    await compare(alice, path, 404)

    async def links():
        return await compare(
            bob,
            f"chats/{saved['chat_id']}/forward-origins",
            origins=[note["message_id"]],
            chat=saved,
        )

    assert await links() == []
    old = await join(api, alice, group_chat, bob)
    [link] = await links()
    assert (
        link["membership_id"] == old["membership_id"]
        and link["message_id"] == original["message_id"]
    )
    (await api.delete(base + "/members/" + account(bob), headers=owner)).raise_for_status()
    await compare(bob, base + "/messages", 404)
    assert await links() == []
    new = await join(api, alice, group_chat, bob)
    assert (await links())[0]["membership_id"] == new["membership_id"] != old["membership_id"]
    await compare(bob, base + "/forward-origins", 409, origins=[original["message_id"]], chat=old)
    assert (await compare(bob, base + "/messages"))["membership_id"] == new["membership_id"]
    (await api.post(base + "/leave", headers=membership(bob, new))).raise_for_status()
    (await api.post(base + "/close", headers=owner)).raise_for_status()
    assert not await links()
    await compare(bob, base + "/events?after=0", 404)
    await compare(alice, base + "/messages", 404)


@pytest.mark.parametrize("pilot", ["v1", "v2", "v2-preview"], indirect=True)
async def test_snapshot_parity_and_outage(pilot, api, users, monkeypatch):
    alice, bob = users
    direct = await open_direct(api, alice, bob)
    await send(api, alice, direct, command("visible"))
    post = transport.post
    calls = []
    fault = None

    async def intercept(service, path, body):
        if path not in (inbox.PATH, inbox.PATH_V2):
            return await post(service, path, body)
        assert service == "chat-read"
        calls.append((path, body))
        if fault == "offline":
            raise AppError("service_unavailable", 503)
        result = await post(service, path, body)
        assert result == await post("chat", path, body)
        if path == inbox.PATH_V2 and fault == "version":
            return {**result, "version": 1}
        return result

    monkeypatch.setattr(transport, "post", intercept)
    headers = auth(bob)
    cold = (await api.get("chats", headers=headers)).raise_for_status().json()
    assert (await api.get("chats", headers=headers)).raise_for_status().json() == cold
    assert [path for path, _ in calls] == [inbox.PATH if pilot == "v1" else inbox.PATH_V2] * 2
    assert calls[1][1]["known"]
    (await api.put("blocks/" + account(alice), headers=headers)).raise_for_status()
    blocked = (await api.get("chats", headers=headers)).raise_for_status().json()
    assert blocked["items"][0]["blocked_by_me"]
    if pilot != "v1":
        fault = "version"
        calls.clear()
        assert (await api.get("chats", headers=headers)).raise_for_status().json() == blocked
        assert [path for path, _ in calls] == [inbox.PATH_V2, inbox.PATH]
        assert not calls[-1][1]["known"]
    fault = "offline"
    assert (await api.get("chats", headers=headers)).status_code == 503


async def test_identity_activity_outage_and_revocation(api, users, monkeypatch):
    alice, bob = users
    chat = await open_direct(api, alice, bob)
    path = f"chats/{chat['chat_id']}/messages"
    post = directory.post
    activity = []

    async def resolve(service, url, body):
        if url == "/internal/resolve":
            activity.append(body["activity"])
            if offline:
                raise AppError("service_unavailable", 503)
        return await post(service, url, body)

    monkeypatch.setattr(directory, "post", resolve)
    offline = False
    headers = auth(alice)
    (await api.get(path, headers=headers | {"X-User-Activity": "1"})).raise_for_status()
    assert activity == [True]
    offline = True
    assert (await api.get(path, headers=headers)).status_code == 503
    offline = False
    (await api.delete("sessions/" + alice["session_id"], headers=headers)).raise_for_status()
    assert (await api.get(path, headers=headers)).status_code == 401


async def test_attachment_metadata_and_avatars(engine, api, users, compare, monkeypatch):
    monkeypatch.setenv("SIMPLECHAT_VOICE_MESSAGES", "1")
    alice, bob = users
    chat = await open_direct(api, alice, bob)

    # Start with processed metadata. Neither reader needs an S3 endpoint or an object.
    async def ready(kind, mime, **meta):
        asset = uuid4()
        now = datetime.now(UTC)
        async with AsyncSession(engine) as session, session.begin():
            session.add(
                AssetRow(
                    id=asset,
                    upload_id=uuid4(),
                    owner_id=UUID(account(alice)),
                    chat_id=UUID(chat["chat_id"]) if kind != "avatar" else None,
                    membership_id=UUID(chat["membership_id"]) if kind != "avatar" else None,
                    name="fixture",
                    kind=kind,
                    size=512,
                    mime=mime,
                    status="ready",
                    created_at=now,
                    available_at=now,
                    input_removed=True,
                    **meta,
                )
            )
        return str(asset)

    avatar = await ready("avatar", "image/jpeg")
    (await api.put("me/avatar", headers=auth(alice), json={"asset_id": avatar})).raise_for_status()
    for kind, asset in (
        ("file", await ready("file", "application/octet-stream")),
        ("photo", await ready("photo", "image/jpeg", width=75, height=126, has_preview=True)),
        ("voice", await ready("voice", "audio/mp4", duration=1.5, waveform=[16] * 48)),
    ):
        body = {"kind": kind, "asset_id": asset, "client_message_id": str(uuid4())}
        sent = await send(api, alice, chat, body)
        page = await compare(bob, f"chats/{chat['chat_id']}/messages")
        assert page["items"][-1]["attachment"] == sent["attachment"]
        [card] = (await api.get("chats", headers=auth(bob))).raise_for_status().json()["items"]
        assert card["avatar_id"] == avatar
        assert card["last_message"]["message_id"] == sent["message_id"]

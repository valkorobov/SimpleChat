"""The private notebook uses the same membership checks and journal as the feed."""

import asyncio
import json

import pytest

from tests.integration import test_api
from tests.integration.test_api import auth, open_direct
from tests.integration.test_forwarding import forward
from tests.integration.test_groups import account, group, join, membership
from tests.integration.test_message_actions import command, send
from tests.socket_client import web_socket

pytestmark = pytest.mark.integration
api = test_api.api
users = test_api.users
admin = test_api.admin
alice_other_device = test_api.alice_other_device


@pytest.fixture(autouse=True)
def forwarding(monkeypatch):
    # The Go services read these settings at startup. The test can toggle Chat separately.
    monkeypatch.setenv("SIMPLECHAT_SAVED_MESSAGES", "1")
    monkeypatch.setenv("SIMPLECHAT_FORWARDING", "1")


async def test_saved_creation_and_rollout(api, users, alice_other_device, monkeypatch, cluster):
    alice, bob = users
    monkeypatch.delenv("SIMPLECHAT_SAVED_MESSAGES", raising=False)
    path = "chats/saved"
    assert (await api.post(path, headers=auth(alice))).status_code == 403
    monkeypatch.setenv("SIMPLECHAT_SAVED_MESSAGES", "1")
    assert (
        await api.post(path, headers=auth(alice), json={"account_id": account(bob)})
    ).status_code == 422
    assert (
        await api.post(path, headers=auth(alice), params={"account_id": account(bob)})
    ).status_code == 422
    assert (
        await api.post("chats/direct", headers=auth(alice), json={"account_id": account(alice)})
    ).json()["code"] == "self_chat"

    async def listing():
        return (
            (await api.get("chats?include_saved=true", headers=auth(alice)))
            .raise_for_status()
            .json()
        )

    before = await listing()
    assert before["capabilities"]["saved_messages"] and not before["items"]
    results = await asyncio.gather(
        *(api.post(path, headers=auth(user)) for user in [alice, alice_other_device])
    )
    assert sorted(result.status_code for result in results) == [200, 201]
    saved = results[0].json()
    assert results[1].json() == saved
    assert saved["title"] == "Избранное" and saved["kind"] == "saved" and saved["peer"] is None
    assert saved["role"] == "member" and saved["members_count"] == 1
    assert (await listing())["items"] == [saved]
    legacy = (await api.get("chats", headers=auth(alice))).json()
    assert not legacy["items"] and "saved_messages" not in legacy["capabilities"]
    monkeypatch.delenv("SIMPLECHAT_SAVED_MESSAGES")
    assert (await api.post(path, headers=auth(bob))).status_code == 403
    assert (await api.post(path, headers=auth(alice))).json() == saved
    note = await send(api, alice_other_device, saved, command("note"))
    async with cluster.engines["chat"].connect() as db:
        events = await db.exec_driver_sql(
            "SELECT count(*) FROM service_outbox "
            "WHERE kind='push.message' AND payload->>'message_id'=$1",
            (note["message_id"],),
        )
        assert events.scalar() == 0
    [current] = (await listing())["items"]
    assert current["last_message"]["message_id"] == note["message_id"]
    assert current["unread_count"] == 0 and not current["read_receipts"]
    assert (await api.post(path, headers=auth(alice))).json() == current
    monkeypatch.setenv("SIMPLECHAT_SAVED_MESSAGES", "1")
    other = (await api.post(path, headers=auth(bob))).json()
    assert other["chat_id"] != saved["chat_id"] and other["membership_id"] != saved["membership_id"]


async def test_saved_realtime_is_private(app, api, users, alice_other_device, monkeypatch):
    monkeypatch.setenv("SIMPLECHAT_SAVED_MESSAGES", "1")
    alice, bob = users
    shared = await open_direct(api, alice, bob)

    async def ticket(user):
        result = await api.post("sessions/ws-tickets", headers=auth(user))
        return result.raise_for_status().json()["ticket"]

    async with (
        web_socket(app, await ticket(alice_other_device)) as owner,
        web_socket(app, await ticket(bob)) as outsider,
    ):
        for connection in (owner, outsider):
            assert json.loads((await connection.get())["text"]) == {"v": 1, "type": "ready"}
        saved = (await api.post("chats/saved", headers=auth(alice))).raise_for_status().json()
        assert json.loads((await owner.get())["text"]) == {"v": 1, "type": "user.changed"}
        assert (await api.post("chats/saved", headers=auth(alice))).status_code == 200
        note = await send(api, alice, saved, command("private"))
        assert json.loads((await owner.get())["text"]) == {
            "v": 1,
            "type": "chat.changed",
            "chat_id": saved["chat_id"],
            "last_event_seq": note["created_seq"],
        }
        # The next shared event must be the first event the outsider receives.
        await send(api, alice, shared, command("shared"))
        assert json.loads((await outsider.get())["text"])["chat_id"] == shared["chat_id"]


async def test_saved_access_and_preferences(api, users, monkeypatch):
    monkeypatch.setenv("SIMPLECHAT_SAVED_MESSAGES", "1")
    alice, bob = users
    saved = (await api.post("chats/saved", headers=auth(alice))).raise_for_status().json()
    peer = await open_direct(api, bob, alice)
    base = "chats/" + saved["chat_id"]
    owner = membership(alice, saved)
    foreign = membership(bob, saved)
    note = await send(api, alice, saved, command("private"))
    key = "messages/" + note["message_id"]
    for path in ["/messages", "/events?after=0", "/" + key + "/context", "/members"]:
        assert (await api.get(base + path, headers=foreign)).status_code == 404
    assert (
        await api.post(base + "/messages", headers=foreign, json=command("fake"))
    ).status_code == 404
    assert (await api.delete(key, headers=foreign)).status_code == 404
    assert (
        await api.post(
            "chats/" + peer["chat_id"] + "/messages",
            headers=membership(bob, peer),
            json=forward(saved, note),
        )
    ).status_code == 404
    assert (await api.get(base + "/members", headers=owner)).status_code == 404
    assert (await api.patch(base, headers=owner, json={"title": "not allowed"})).status_code == 403
    assert (
        await api.post(base + "/invites", headers=owner, json={"account_id": account(bob)})
    ).status_code == 403
    assert (await api.post(base + "/leave", headers=owner)).status_code == 403
    for changes in [{"muted": True, "pinned": True}, {"hidden": True}, {"muted": False}]:
        assert (
            await api.patch(base + "/preferences", headers=owner, json=changes)
        ).status_code == 422
    for setting in ["pinned", "archived"]:
        assert (
            await api.patch(base + "/preferences", headers=owner, json={setting: True})
        ).status_code == 204
    changed = (await api.post("chats/saved", headers=auth(alice))).json()
    assert changed["archived"] and not changed["pinned_at"] and not changed["muted"]
    updated = await api.patch(key, headers=owner, json={"expected_version": 1, "text": "edited"})
    assert updated.raise_for_status().json()["text"] == "edited"
    assert (await api.put(key + "/reactions/heart", headers=owner)).is_success
    assert (await api.delete(key, headers=owner)).raise_for_status().json()["deleted_at"]


async def test_saved_forwarding_retains_only_original_access(api, users, monkeypatch):
    monkeypatch.setenv("SIMPLECHAT_SAVED_MESSAGES", "1")
    alice, bob = users
    saved = (await api.post("chats/saved", headers=auth(alice))).json()
    room = await group(api, bob)
    joined = await join(api, bob, room, alice)
    msg = await send(api, bob, room, command("list"))
    copy = await send(api, alice, saved, forward(joined, msg))
    link = "chats/" + saved["chat_id"] + "/forward-origins"
    query = {"message_ids": [copy["message_id"]]}
    me = membership(alice, saved)
    assert (await api.post(link, headers=me, json=query)).json()[0]["group_title"] == room["title"]
    (
        await api.post("chats/" + room["chat_id"] + "/leave", headers=membership(alice, joined))
    ).raise_for_status()
    assert (await api.post(link, headers=me, json=query)).json() == []
    direct = await open_direct(api, alice, bob)
    again = await send(api, alice, direct, forward(saved, copy))
    assert again["forwarded_from"] == copy["forwarded_from"]
    personal = await send(api, alice, saved, command("note"))
    sent = await send(api, alice, direct, forward(saved, personal))
    assert sent["forwarded_from"] == {"author_display_name": alice["profile"]["display_name"]}
    assert saved["chat_id"] not in str(sent)
    assert (
        await api.post(
            "chats/" + direct["chat_id"] + "/forward-origins",
            headers=membership(alice, direct),
            json={"message_ids": [sent["message_id"]]},
        )
    ).json() == []

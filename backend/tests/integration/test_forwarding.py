import asyncio
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest

from tests.integration import test_api
from tests.integration.go_service import go_service
from tests.integration.test_api import open_direct
from tests.integration.test_groups import group, items, join, membership
from tests.integration.test_message_actions import command, send

pytestmark = pytest.mark.integration
api = test_api.api
users = test_api.users
admin = test_api.admin


def forward(chat, row):
    return dict(
        kind="forward",
        client_message_id=str(uuid4()),
        source_chat_id=chat["chat_id"],
        source_membership_id=chat["membership_id"],
        source_message_id=row["message_id"],
        source_content_version=row["content_version"],
    )


@pytest.fixture(autouse=True)
def forwarding(monkeypatch):
    monkeypatch.setenv("SIMPLECHAT_FORWARDING", "1")


@asynccontextmanager
async def forwarding_disabled(app, monkeypatch):
    # A running Go process cannot see changes to the parent environment.
    with monkeypatch.context() as patch:
        patch.delenv("SIMPLECHAT_FORWARDING", raising=False)
        if app.cluster.go_writer_url:
            async with go_service(
                app.cluster.go_writer_url,
                app.cluster.settings.web_origin,
                app.apps["identity"],
                writer=True,
            ) as service:
                patch.setitem(app.apps, "chat-write", service)
                yield
        else:
            yield


async def test_forward_privacy_replay_and_reforward(app, api, users, monkeypatch):
    alice, bob = users
    source = await group(api, alice)
    target = await open_direct(api, alice, bob)
    original = await send(api, alice, source, command("hello"))
    req = forward(source, original)
    path = f"chats/{target['chat_id']}/"
    owner = membership(alice, target)

    async def publish(**changes):
        return await api.post(path + "messages", headers=owner, json=req | changes)

    async with forwarding_disabled(app, monkeypatch):
        assert (await publish()).status_code == 403
    assert (await publish(text="fake")).status_code == 422
    assert (await publish(source_content_version=2)).status_code == 409
    assert (await publish(source_membership_id=str(uuid4()))).status_code == 404
    results = await asyncio.gather(publish(), publish())
    assert sorted(r.status_code for r in results) == [200, 201]
    copy = results[0].json()
    assert copy["forwarded_from"] == {"author_display_name": alice["profile"]["display_name"]}
    assert copy["text"] == "hello" and not copy["can_edit"] and source["chat_id"] not in str(copy)
    assert (await publish(source_content_version=2)).json()["code"] == "idempotency_conflict"
    assert (
        await api.patch(
            "messages/" + copy["message_id"],
            headers=owner,
            json={"expected_version": 1, "text": "oops"},
        )
    ).status_code == 422
    peer = await open_direct(api, bob, alice)

    async def origins(actor, chat):
        return (
            (
                await api.post(
                    path + "forward-origins",
                    headers=membership(actor, chat),
                    json={"message_ids": [copy["message_id"]]},
                )
            )
            .raise_for_status()
            .json()
        )

    assert await origins(bob, peer) == []
    (link,) = await origins(alice, target)
    assert link["group_title"] == source["title"] and link["message_id"] == original["message_id"]
    other = await group(api, bob)
    second = await send(api, bob, other, forward(peer, copy))
    assert second["forwarded_from"] == copy["forwarded_from"]
    joined = await join(api, alice, source, bob)
    assert (await origins(bob, peer))[0]["membership_id"] == joined["membership_id"]
    base = f"chats/{source['chat_id']}"
    (
        await api.patch(base, json={"title": "Новое имя"}, headers=membership(alice, source))
    ).raise_for_status()
    (await api.post(base + "/leave", headers=membership(bob, joined))).raise_for_status()
    assert await origins(bob, peer) == []
    rejoined = await join(api, alice, source, bob)
    assert rejoined["membership_id"] != joined["membership_id"]
    assert (await origins(bob, peer))[0]["group_title"] == source["title"]
    reforwarded = await api.post(
        f"chats/{other['chat_id']}/forward-origins",
        headers=membership(bob, other),
        json={"message_ids": [second["message_id"]]},
    )
    assert reforwarded.json() == [
        link | {"copy_id": second["message_id"], "membership_id": rejoined["membership_id"]}
    ]
    await api.delete("messages/" + original["message_id"], headers=membership(alice, source))
    assert "message_id" not in (await origins(bob, peer))[0]
    async with forwarding_disabled(app, monkeypatch):
        assert (await publish()).json()["message_id"] == copy["message_id"]
        await api.delete("messages/" + copy["message_id"], headers=owner)
        assert "forwarded_from" not in (await publish()).json()
        assert not await origins(alice, target)


async def test_direct_author_reply_and_simultaneous_opposite_forwards(api, users, admin):
    alice, bob = users
    direct = await open_direct(api, alice, bob)
    peer = await open_direct(api, bob, alice)
    other = await group(api, alice)
    question = await send(api, alice, direct, command("private"))
    answer = await send(
        api, bob, peer, command("reply") | {"reply_to_message_id": question["message_id"]}
    )
    stickers = (await items(api, alice, "sticker-packs"))[0]["stickers"]
    sticker = await send(
        api,
        alice,
        other,
        dict(kind="sticker", client_message_id=str(uuid4()), sticker_id=stickers[0]["sticker_id"]),
    )
    async with asyncio.timeout(10):
        copy, icon = await asyncio.gather(
            send(api, alice, other, forward(direct, answer)),
            send(api, alice, direct, forward(other, sticker)),
        )
    assert copy["forwarded_from"] == {"author_display_name": bob["profile"]["display_name"]}
    assert copy["text"] == "reply" and not copy.get("reply_to")
    assert icon["sticker_id"] == sticker["sticker_id"]
    response = await api.post(
        f"chats/{other['chat_id']}/forward-origins",
        headers=membership(alice, other),
        json={"message_ids": [copy["message_id"]]},
    )
    assert response.json() == [] and "no-store" in response.headers["cache-control"]
    again = await send(
        api, alice, other, command("new") | {"reply_to_message_id": copy["message_id"]}
    )
    assert again["reply_to"]["message_id"] == copy["message_id"]
    assert "forwarded_from" not in again["reply_to"]

    private = await open_direct(api, alice, admin)
    original_path = "messages/" + answer["message_id"]
    (
        await api.put(original_path + "/reactions/heart", headers=membership(alice, direct))
    ).raise_for_status()
    third = await send(api, alice, private, forward(direct, answer))
    assert third["forwarded_from"] == copy["forwarded_from"]
    assert not third["reactions"] and third["text"] == answer["text"]
    assert third["sender_id"] == alice["profile"]["account_id"]
    edit = await api.patch(
        original_path, headers=membership(bob, peer), json={"text": "new", "expected_version": 1}
    )
    edit.raise_for_status()
    stale = await api.post(
        f"chats/{private['chat_id']}/messages",
        headers=membership(alice, private),
        json=forward(direct, answer),
    )
    assert stale.status_code == 409 and stale.json()["code"] == "forward_source_changed"
    assert (await items(api, alice, f"chats/{private['chat_id']}/messages"))[0] == third

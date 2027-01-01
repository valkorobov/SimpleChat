"""List parity across Inbox modes, including the actual private HTTP wire format."""

from dataclasses import replace
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import TypeAdapter
from sqlalchemy import text

from simplechat.bootstrap import inbox
from simplechat.conversations.application.ports.inbound import ChatSnapshotV2
from tests.integration import test_api, test_media
from tests.integration.test_api import auth, open_direct
from tests.integration.test_forwarding import forward
from tests.integration.test_groups import account, group, join, membership
from tests.integration.test_message_actions import command, send

pytestmark = pytest.mark.integration
api = test_api.api
admin = test_api.admin
users = test_api.users
objects = test_media.objects


@pytest.fixture(autouse=True, params=["v2", "v2-preview"])
def mode(request, cluster, monkeypatch):
    # Enable the authoritative list route for direct HTTP parity checks only.
    cluster.settings = replace(cluster.settings, legacy_list=True)
    monkeypatch.setenv("SIMPLECHAT_VOICE_MESSAGES", "1")
    monkeypatch.setenv("SIMPLECHAT_INBOX_SNAPSHOT", request.param)
    monkeypatch.setenv("SIMPLECHAT_SAVED_MESSAGES", "1")
    monkeypatch.setenv("SIMPLECHAT_FORWARDING", "1")
    monkeypatch.setenv("SIMPLECHAT_PROFILE_EDIT", "1")
    monkeypatch.delenv("SIMPLECHAT_PROFILE_EDIT_ACCOUNTS", raising=False)
    return request.param


@pytest.fixture
async def compare(app, api, mode, monkeypatch):
    """Compare every public field and the order against Chat's full, uncached list."""
    post = app.inbox_rpc.post
    wire = TypeAdapter(ChatSnapshotV2)
    calls = []

    async def observe(service, path, body):
        reply = await post(service, path, body)
        if path in (inbox.PATH, inbox.PATH_V2):
            calls.append((path, reply.json()))
        return reply

    monkeypatch.setattr(app.inbox_rpc, "post", observe)

    async def read(user, *, include_saved=True, reuse=None):
        url = "chats?include_saved=true" if include_saved else "chats"
        calls.clear()
        actual = (await api.get(url, headers=auth(user))).raise_for_status().json()
        # A successful v1 fallback would otherwise mask a broken v2 response.
        [(path, raw)] = calls
        assert path == inbox.PATH_V2
        page = wire.validate_python(raw)
        hits = {str(r.entry.chat_id) for r in page.items if r.last_message == "reuse"}
        if mode == "v2":
            assert not hits
        elif reuse is not None:
            assert hits == {chat["chat_id"] for chat in reuse}
        expected = (await reference.get(url, headers=auth(user))).raise_for_status().json()
        assert actual == expected
        return actual, {str(r.entry.chat_id): r for r in page.items}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app.apps["chat"]),
        base_url=api.base_url,
        headers=api.headers,
    ) as reference:
        yield read


@pytest.mark.parametrize("mode", ["v2-preview"], indirect=True)
async def test_second_batch_and_missing_peer_never_drop_rows(engine, api, admin, compare):
    async with engine.begin() as conn:
        await conn.execute(
            text("""
                WITH pairs AS (
                    SELECT gen_random_uuid() AS chat, gen_random_uuid() AS peer,
                           CAST(:reader AS uuid) AS reader, n
                    FROM generate_series(1, 501) n
                ), rooms AS (
                    INSERT INTO chats(id, kind, created_at)
                    SELECT chat, 'direct', now() FROM pairs
                ), links AS (
                    INSERT INTO direct_chats(chat_id, first_account_id, second_account_id)
                    SELECT chat, least(reader,peer), greatest(reader,peer) FROM pairs
                ), profiles AS (
                    INSERT INTO chat_profiles(account_id, username, display_name, updated_at)
                    SELECT peer, 'user' || n, 'Peer', now() FROM pairs
                )
                INSERT INTO memberships(id, chat_id, account_id, opened_at)
                SELECT gen_random_uuid(), chat, reader, now() FROM pairs
                UNION ALL
                SELECT gen_random_uuid(), chat, peer, now() FROM pairs
            """),
            {"reader": UUID(account(admin))},
        )
    cold, rows = await compare(admin, reuse=[])
    assert len(rows) == len(cold["items"]) == 501
    assert all(r.last_message is None for r in rows.values())
    warm, rows = await compare(admin, reuse=cold["items"])
    assert warm == cold and all(r.unread_count is None for r in rows.values())
    async with engine.begin() as conn:
        await conn.exec_driver_sql("DELETE FROM chat_profiles WHERE username = 'user501'")
    assert (await api.get("chats", headers=auth(admin))).status_code == 503


async def test_saved_filter_and_direct_preview_changes(api, users, compare):
    alice, bob = users
    empty, rows = await compare(bob)
    assert not empty["items"] and not rows
    direct = await open_direct(api, alice, bob)
    # The peer must not see the unopened, empty direct chat.
    assert (await compare(bob))[0] == empty
    saved = (await api.post("chats/saved", headers=auth(bob))).raise_for_status().json()
    hidden, rows = await compare(bob, include_saved=False, reuse=[])
    assert not hidden["items"] and "saved_messages" not in hidden["capabilities"]
    assert rows[saved["chat_id"]].last_message is None
    visible, _ = await compare(bob, reuse=[saved])
    assert visible["items"] == [saved] and visible["capabilities"]["saved_messages"]

    msg = await send(api, alice, direct, command("original"))
    page, _ = await compare(bob, reuse=[saved])
    peer = next(item for item in page["items"] if item["kind"] == "direct")
    assert peer["unread_count"] == 1
    copy = await send(api, bob, saved, forward(peer, msg))
    page, rows = await compare(bob, reuse=[direct])
    assert rows[saved["chat_id"]].unread_count == 0
    assert page["items"][0]["last_message"]["message_id"] == copy["message_id"]
    legacy, rows = await compare(bob, include_saved=False, reuse=[direct, saved])
    assert legacy["items"] == [peer] and all(r.unread_count is None for r in rows.values())

    path = "messages/" + msg["message_id"]
    sender = membership(alice, direct)
    edit = await api.patch(path, headers=sender, json={"text": "edited", "expected_version": 1})
    assert edit.is_success
    page, _ = await compare(bob, include_saved=False, reuse=[saved])
    [changed] = page["items"]
    assert changed["last_message"]["text"] == "edited" and changed["unread_count"] == 1
    assert (await api.put(path + "/reactions/heart", headers=membership(bob, peer))).is_success
    page, _ = await compare(bob, include_saved=False, reuse=[saved])
    assert int(page["items"][0]["last_event_seq"]) > int(changed["last_event_seq"])
    deleted = (await api.delete(path, headers=sender)).raise_for_status().json()
    page, _ = await compare(bob, include_saved=False, reuse=[saved])
    [marker] = page["items"]
    assert marker["last_message"]["deleted_at"] == deleted["deleted_at"]
    assert not marker["last_message"]["text"] and not marker["unread_count"]
    await compare(bob, reuse=[direct, saved])


async def test_live_fields_on_warm_rows_and_group_changes_without_broker(
    app, api, users, compare, monkeypatch
):
    alice, bob = users
    direct = await open_direct(api, alice, bob)
    msg = await send(api, alice, direct, command("hello"))
    peer = await open_direct(api, bob, alice)
    room = await group(api, alice)
    old = await join(api, alice, room, bob)
    await send(api, alice, room, command("news"))
    await compare(alice, reuse=[])
    await compare(bob, reuse=[])

    updated = await api.patch(
        "me/profile", headers=auth(alice), json={"expected_version": 1, "display_name": "Alicia"}
    )
    assert updated.is_success
    page, rows = await compare(bob, reuse=[direct])
    assert all(r.unread_count is None for r in rows.values())
    cards = {item["kind"]: item for item in page["items"]}
    assert cards["direct"]["title"] == cards["direct"]["peer"]["display_name"] == "Alicia"
    assert cards["group"]["last_message"]["author"]["display_name"] == "Alicia"

    async def paused(cluster):
        pass

    monkeypatch.setattr(app.broker, "drain", paused)
    base = "chats/" + peer["chat_id"]
    read = await api.put(
        base + "/read",
        headers=auth(bob),
        json={"membership_id": peer["membership_id"], "last_read_seq": msg["created_seq"]},
    )
    assert read.is_success
    _, rows = await compare(bob, reuse=[])
    assert rows[peer["chat_id"]].unread_count == 0
    page, _ = await compare(alice, reuse=[direct])
    other_side = next(item for item in page["items"] if item["kind"] == "direct")
    assert other_side["read_receipts"] == [{"after_seq": "0", "through_seq": msg["created_seq"]}]

    for fields in ({"pinned": True, "muted": True}, {"archived": True}, {"hidden": True}):
        change = await api.patch(base + "/preferences", headers=membership(bob, peer), json=fields)
        assert change.is_success
        page, _ = await compare(bob, reuse=[direct])
        current = next(item for item in page["items"] if item["kind"] == "direct")
        assert current["muted"]
        if "pinned" in fields:
            assert page["items"][0] == current and current["pinned_at"]
        else:
            assert fields.items() <= current.items()

    block = "blocks/" + account(alice)
    assert (await api.put(block, headers=auth(bob))).is_success
    for user in users:
        page, _ = await compare(user, reuse=[direct])
        current = next(item for item in page["items"] if item["kind"] == "direct")
        assert current["blocked"] and current["blocked_by_me"] == (user == bob)
    assert (await api.delete(block, headers=auth(bob))).is_success
    owner = membership(alice, room)
    base = "chats/" + room["chat_id"]
    assert (await api.delete(base + "/members/" + account(bob), headers=owner)).is_success
    page, _ = await compare(bob, reuse=[direct])
    [remaining] = page["items"]
    assert not remaining["blocked"] and remaining["kind"] == "direct"
    joined = await join(api, alice, room, bob)
    _, rows = await compare(bob, reuse=[direct])
    current_group = rows[room["chat_id"]]
    assert str(current_group.entry.membership_id) == joined["membership_id"] != old["membership_id"]
    assert current_group.unread_count == 0
    transfer = await api.post(
        base + "/transfer-ownership", headers=owner, json={"account_id": account(bob)}
    )
    assert transfer.is_success
    _, rows = await compare(bob, reuse=[direct])
    assert rows[room["chat_id"]].entry.role == "owner"
    assert (await api.post(base + "/leave", headers=owner)).is_success
    assert (await api.post(base + "/close", headers=membership(bob, joined))).is_success
    page, _ = await compare(bob, reuse=[direct])
    assert page["items"] == [remaining]


@pytest.mark.parametrize("mode", ["v2-preview"], indirect=True)
async def test_invalid_snapshots_and_unavailable_dependencies(
    app, api, users, cluster, monkeypatch
):
    alice, bob = users
    direct = await open_direct(api, alice, bob)
    await send(api, alice, direct, command("first"))
    headers = auth(bob)
    expected = (await api.get("chats", headers=headers)).raise_for_status().json()
    post = app.inbox_rpc.post
    calls = []
    fault = None

    async def intercept(service, path, request):
        body = await request.json() if path in (inbox.PATH, inbox.PATH_V2) else None
        calls.append((path, body))
        if fault == path:
            return httpx.Response(503)
        result = await post(service, path, request)
        if path == inbox.PATH_V2 and fault == "version":
            return httpx.Response(200, json={**result.json(), "version": 1})
        if path in (inbox.PATH, inbox.PATH_V2) and fault == "truncated":
            return httpx.Response(200, json={**result.json(), "items": []})
        return result

    monkeypatch.setattr(app.inbox_rpc, "post", intercept)
    identity = (
        ["/internal/resolve-inbox"]
        if app.inbox_rpc.combined
        else ["/internal/resolve", "/internal/security-preview"]
    )
    for fault in ("version", "truncated", inbox.PATH_V2, *reversed(identity)):
        calls.clear()
        response = await api.get("chats", headers=headers)
        paths = [path for path, _ in calls if path in (*identity, inbox.PATH_V2, inbox.PATH)]
        if fault in ("version", "truncated"):
            assert paths == [*identity, inbox.PATH_V2, inbox.PATH]
            assert next(body for path, body in calls if path == inbox.PATH)["known"] == {}
        elif fault == inbox.PATH_V2:
            assert paths == [*identity, inbox.PATH_V2, inbox.PATH_V2]
        else:
            # The Go client retries an unavailable, passive read once.
            assert paths == [*identity[: identity.index(fault)], fault, fault]
        if fault == "version":
            assert response.raise_for_status().json() == expected
        else:
            assert response.status_code == 503

    fault = None
    assert (await api.get("chats", headers=headers)).raise_for_status().json() == expected
    engine = cluster.engines["inbox"]
    async with engine.begin() as conn:
        await conn.exec_driver_sql("ALTER TABLE inbox_counts RENAME TO unavailable_counts")
    try:
        await send(api, alice, direct, command("during outage"))
        calls.clear()
        fresh = (await api.get("chats", headers=headers)).raise_for_status().json()
        [request] = [body for path, body in calls if path in (inbox.PATH, inbox.PATH_V2)]
        assert request["known"] == {} and request["previews"] == []
        assert fresh["items"][0]["last_message"]["text"] == "during outage"
        assert fresh["items"][0]["unread_count"] == 2
    finally:
        async with engine.begin() as conn:
            await conn.exec_driver_sql("ALTER TABLE unavailable_counts RENAME TO inbox_counts")
    assert (await api.get("chats", headers=headers)).raise_for_status().json() == fresh


@pytest.mark.parametrize("mode", ["v2-preview"], indirect=True)
async def test_media_and_avatar_refresh(objects, api, users, compare):
    alice, bob = users
    direct = await open_direct(api, alice, bob)
    owner = membership(alice, direct)
    for kind in ("photo", "voice"):
        if kind == "photo":
            grant = await test_media.upload(api, owner, direct, test_media.picture())
        else:
            grant = await test_media.upload(
                api, owner, direct, await test_media.voice_clip(), kind, "voice.webm", "audio/webm"
            )
        body = {"kind": kind, "asset_id": grant["asset_id"], "client_message_id": str(uuid4())}
        msg = await send(api, alice, direct, body)
        page, _ = await compare(bob, reuse=[])
        assert page["items"][0]["last_message"]["message_id"] == msg["message_id"]
        await compare(bob, reuse=[direct])
    await compare(alice, reuse=[])
    grant = await test_media.upload(api, auth(alice), None, test_media.picture(), "avatar")
    avatar = grant["asset_id"]
    save = await api.put("me/avatar", headers=auth(alice), json={"asset_id": avatar})
    assert save.is_success
    mine, _ = await compare(alice, reuse=[direct])
    theirs, _ = await compare(bob, reuse=[direct])
    assert mine["own_avatar_id"] == theirs["items"][0]["avatar_id"] == avatar

"""Chat read contract, with parity checks against the Go server when configured."""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from simplechat.bootstrap import databases, inbox, transport
from simplechat.identity.application.use_cases.sessions import SessionService
from simplechat.media.infrastructure.persistence.models import AssetRow
from simplechat.shared.errors import AppError
from simplechat.sync.infrastructure.persistence.journal import PostgresChangeJournal
from tests.integration import test_api
from tests.integration.go_service import go_service
from tests.integration.test_api import auth, open_direct
from tests.integration.test_forwarding import forward
from tests.integration.test_groups import account, group, join, membership
from tests.integration.test_message_actions import command, send
from tests.integration.test_message_replies import marker, reply

pytestmark = pytest.mark.integration
api = test_api.api
admin = test_api.admin
users = test_api.users


def test_reader_grants_match_migration():
    sql = Path(__file__).resolve().parents[2] / "chat-read-go/internal/server/grants.sql"
    assert sql.read_text().strip() == databases.CHAT_READ_GRANTS_SQL.strip()


@pytest.mark.skipif(not os.getenv("SIMPLECHAT_TEST_CHAT_READ_GO"), reason="Go binary only")
async def test_go_reader_refuses_extra_privileges(app, chat_admin):
    # The first reader has started successfully with the normal grants. A fresh
    # process must refuse this exact DB once the read-only contract is broken.
    await chat_admin.execute("GRANT TEMP ON DATABASE chat_db TO sc_chat_read")
    with pytest.raises(RuntimeError, match="chat-read exited during startup"):
        async with go_service(
            app.cluster.go_reader_url, app.cluster.settings.web_origin, app.apps["identity"]
        ):
            pytest.fail("Chat Read accepted TEMP privileges")


@pytest.fixture(autouse=True)
def pilot(monkeypatch, request):
    mode = getattr(request, "param", "v1")
    monkeypatch.setenv("SIMPLECHAT_INBOX_SNAPSHOT", mode)
    monkeypatch.setenv("SIMPLECHAT_FORWARDING", "1")
    monkeypatch.setenv("SIMPLECHAT_SAVED_MESSAGES", "1")
    return mode


@pytest.fixture
async def compare_http(app, api):
    # No activity header on these comparisons. Resolve the real session on both services.
    async with AsyncClient(
        transport=ASGITransport(app=app.apps["chat"]), base_url=api.base_url, headers=api.headers
    ) as writer:

        async def read(method, path, status=200, **kwargs):
            writer.cookies.update(api.cookies)
            actual = await api.request(method, path, **kwargs)
            assert actual.status_code == status
            assert actual.headers["cache-control"] == "no-store"
            assert actual.headers["x-content-type-options"] == "nosniff"
            if app.chat_read == "chat-read":
                expected = await writer.request(method, path, **kwargs)
                assert expected.status_code == status
                assert actual.json() == expected.json()
                for name in ("cache-control", "x-content-type-options"):
                    assert actual.headers[name] == expected.headers[name]
            return actual.json()

        yield read


@pytest.fixture
def compare(compare_http):
    async def read(user, path, status=200, *, origins=None, chat=None):
        if origins is not None:
            return await compare_http(
                "POST", path, status, headers=membership(user, chat), json={"message_ids": origins}
            )
        return await compare_http("GET", path, status, headers=auth(user))

    return read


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


async def test_validation_and_web_session(api, users, compare, compare_http):
    alice, bob = users
    chat = await open_direct(api, alice, bob)
    message = await send(api, alice, chat, command("Привет!"))
    base = f"chats/{chat['chat_id']}"
    history = base + "/messages"
    origins = base + "/forward-origins"
    for query in ("before=0", "before=01", "before=9223372036854775808", "limit=0", "limit=101"):
        await compare(alice, history + "?" + query, 422)
    for raw_limit in ("1.0", "1_0", "%201", "01.00"):
        await compare(alice, history + "?limit=" + raw_limit)
        await compare(alice, base + "/events?after=0&limit=" + raw_limit)
    for query in ("", "?after=-1", "?after=0&limit=201", "?after=0&limit=1.5"):
        await compare(alice, base + "/events" + query, 422)
    await compare(alice, base + "/events?after=2", 410)
    await compare(alice, history + f"/{uuid4()}/context", 404)
    await compare(alice, origins, 422, origins=[], chat=chat)
    await compare(alice, origins, 422, origins=["bad-id"], chat=chat)
    body = {"message_ids": [message["message_id"]]}
    await compare_http(
        "POST",
        origins,
        422,
        headers=membership(alice, chat) | {"Content-Type": "text/plain"},
        json=body,
    )
    await compare_http("GET", history, 401)
    await compare_http("GET", history, 400, headers={"Authorization": auth(alice)["Authorization"]})
    await compare_http("GET", history, 422, headers=auth(alice) | {"X-Session-Id": "bad-id"})
    await compare_http(
        "GET", history, 401, headers=[*auth(alice).items(), ("X-Session-Id", alice["session_id"])]
    )
    await compare_http(
        "GET", history, 401, headers=auth(alice) | {"X-Session-Id": bob["session_id"]}
    )
    await compare_http("GET", history, 403, headers=auth(alice) | {"Origin": "https://chat.test"})

    web = {"X-SimpleChat-Client": "web"}
    csrf = {"Origin": "https://chat.test", "X-CSRF-Protection": "1"}
    login = await api.post(
        "sessions",
        headers=web | csrf,
        json={"login": "private_alice", "password": test_api.PASSWORD},
    )
    web["X-Session-Id"] = login.raise_for_status().json()["session_id"]
    await compare_http("GET", history, headers=web)
    await compare_http("GET", history, 403, headers=web | {"Origin": "https://other.test"})
    await compare_http("GET", history, 403, headers=web | auth(alice))
    web["X-Membership-Id"] = chat["membership_id"]
    await compare_http("POST", origins, 403, headers=web, json=body)
    await compare_http("POST", origins, 403, headers=web | {"Origin": csrf["Origin"]}, json=body)
    assert await compare_http("POST", origins, headers=web | csrf, json=body) == []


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
    await compare(bob, base + "/events?after=0")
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


async def test_snapshot_requires_inbox_key(app):
    use_go = bool(os.getenv("SIMPLECHAT_TEST_CHAT_READ_GO"))
    assert app.chat_read == ("chat-read" if use_go else "chat")
    assert ("chat-read" in app.apps) == use_go
    async with AsyncClient(
        transport=ASGITransport(app=app.apps[app.chat_read]), base_url=f"http://{app.chat_read}"
    ) as reader:
        for path in (inbox.PATH, inbox.PATH_V2):
            for key in ("SIMPLECHAT_INTERNAL_TOKEN", "SIMPLECHAT_CHAT_READ_IDENTITY_RPC_KEY"):
                response = await reader.post(
                    path, headers={"X-Internal-Token": os.environ[key]}, json={}
                )
                assert response.status_code == 403 and response.json() == {"code": "forbidden"}
            headers = {"X-Internal-Token": os.environ["SIMPLECHAT_INBOX_RPC_KEY"]}
            invalid = await reader.post(path, headers=headers, json={})
            assert invalid.status_code == 422 and invalid.json() == {"code": "invalid_request"}


def _ordered(page):
    # Private snapshot rows have no defined order. Inbox sorts the public cards.
    if "reuse" in page:
        return {
            **page,
            "items": sorted(page["items"], key=lambda item: item["chat_id"]),
            "reuse": sorted(page["reuse"]),
        }
    return {**page, "items": sorted(page["items"], key=lambda item: item[0][0])}


@pytest.mark.parametrize("pilot", ["v1", "v2", "v2-preview"], indirect=True)
async def test_snapshot_parity_and_outage(pilot, app, api, users, monkeypatch):
    alice, bob = users
    direct = await open_direct(api, alice, bob)
    message = await send(api, alice, direct, command("visible"))
    room = await group(api, alice)
    await join(api, alice, room, bob)
    await send(api, alice, room, command("Новости"))
    saved = (await api.post("chats/saved", headers=auth(bob))).raise_for_status().json()
    post = app.inbox_rpc.post
    calls = []
    fault = None

    async def intercept(service, path, request):
        if path not in (inbox.PATH, inbox.PATH_V2):
            return await post(service, path, request)
        assert service == app.chat_read
        calls.append((path, await request.json()))
        if fault == "offline":
            return Response(503)
        result = await post(service, path, request)
        if service == "chat-read":
            expected = await post("chat", path, request)
            assert _ordered(result.json()) == _ordered(expected.json())
        if path == inbox.PATH_V2 and fault == "version":
            return Response(200, json={**result.json(), "version": 1})
        return result

    monkeypatch.setattr(app.inbox_rpc, "post", intercept)
    headers = auth(bob)
    url = "chats?include_saved=true"
    cold = (await api.get(url, headers=headers)).raise_for_status().json()
    assert (await api.get(url, headers=headers)).raise_for_status().json() == cold
    assert [path for path, _ in calls] == [inbox.PATH if pilot == "v1" else inbox.PATH_V2] * 2
    assert len(calls[1][1]["known"]) == 3
    if pilot == "v2-preview":
        assert saved["membership_id"] in calls[1][1]["previews"]
    changed = await api.patch(
        "messages/" + message["message_id"],
        headers=membership(alice, direct),
        json={"text": "edited", "expected_version": 1},
    )
    changed.raise_for_status()
    (await api.put("blocks/" + account(alice), headers=headers)).raise_for_status()
    blocked = (await api.get(url, headers=headers)).raise_for_status().json()
    [peer] = [row for row in blocked["items"] if row["chat_id"] == direct["chat_id"]]
    assert peer["blocked_by_me"] and peer["last_message"]["text"] == "edited"
    if pilot != "v1":
        fault = "version"
        calls.clear()
        assert (await api.get(url, headers=headers)).raise_for_status().json() == blocked
        assert [path for path, _ in calls] == [inbox.PATH_V2, inbox.PATH]
        assert not calls[-1][1]["known"]
    fault = "offline"
    assert (await api.get("chats", headers=headers)).status_code == 503


async def test_identity_activity_outage_and_revocation(
    app, api, users, identity_engine, monkeypatch
):
    alice, bob = users
    chat = await open_direct(api, alice, bob)
    path = f"chats/{chat['chat_id']}/messages"
    headers = auth(alice)
    # A Go Session process is always running for WSS, independently of HTTP routing.
    if app.session_url:
        await _check_go_outage(api, path, headers, app.apps["session"], identity_engine)
    else:
        await _check_python_outage(api, path, headers, monkeypatch)
    (await api.delete("sessions/" + alice["session_id"], headers=headers)).raise_for_status()
    assert (await api.get(path, headers=headers)).status_code == 401


async def _check_go_outage(api, path, headers, service, engine):
    async with AsyncClient(transport=ASGITransport(app=service), base_url="http://session") as rpc:

        async def counters():
            return (await rpc.get("/internal/stats")).raise_for_status().json()

        # A failed request must not silently fall back to Identity, which
        # remains healthy and keeps full access to the disposable database.
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE sessions SET last_user_activity_at=now() - interval '5 minutes' WHERE id=:sid"
                ),
                {"sid": UUID(headers["X-Session-Id"])},
            )
        active = headers | {"X-User-Activity": "1"}
        start = await counters()
        (await api.get(path, headers=active)).raise_for_status()
        assert (await counters())["updated"] == start["updated"] + 1
        async with engine.begin() as conn:
            await conn.exec_driver_sql("REVOKE SELECT (access_hash) ON sessions FROM sc_session")
        try:
            assert (await api.get(path, headers=active)).status_code == 503
            assert (await counters())["resolve"] == start["resolve"] + 2
            assert (await api.get(path, headers=headers)).status_code == 503
            assert (await counters())["resolve"] == start["resolve"] + 4
        finally:
            async with engine.begin() as conn:
                await conn.exec_driver_sql("GRANT SELECT (access_hash) ON sessions TO sc_session")
        (await api.get(path, headers=headers)).raise_for_status()


async def _check_python_outage(api, path, headers, monkeypatch):
    resolve = SessionService.resolve
    activity = []

    async def intercept(self, *args, **kwargs):
        activity.append(kwargs["activity"])
        if offline:
            raise AppError("service_unavailable", 503)
        return await resolve(self, *args, **kwargs)

    monkeypatch.setattr(SessionService, "resolve", intercept)
    offline = False
    (await api.get(path, headers=headers | {"X-User-Activity": "1"})).raise_for_status()
    assert activity == [True]
    offline = True
    assert (await api.get(path, headers=headers | {"X-User-Activity": "1"})).status_code == 503
    assert activity == [True, True]  # Failed activity writes must not be retried.
    assert (await api.get(path, headers=headers)).status_code == 503
    assert activity == [True, True, False, False]  # One retry is safe for reads.
    offline = False


async def test_attachment_metadata_and_avatars(engine, app, api, users, compare, monkeypatch):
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
        for path in (inbox.PATH, inbox.PATH_V2):
            body = {"account_id": account(bob), "known": {}}
            if path == inbox.PATH_V2:
                body["previews"] = []
            actual = await transport.post(app.chat_read, path, body)
            assert actual["total"] == len(actual["items"]) == 1
            if app.chat_read == "chat-read":
                assert actual == await transport.post("chat", path, body)

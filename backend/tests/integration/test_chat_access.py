"""Compare the private Python Chat and Go Chat Read RPCs on the same committed data."""

import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from uuid import UUID, uuid4

import asyncpg
import pytest
from httpx import ASGITransport, AsyncClient

from tests.integration import test_api
from tests.integration.stack import Gateway
from tests.integration.test_api import Session, auth, open_direct
from tests.integration.test_groups import Chat, account, group, join, membership
from tests.integration.test_message_actions import command, send

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("SIMPLECHAT_TEST_CHAT_READ_GO"), reason="Go binary only"),
]
api = test_api.api
admin = test_api.admin
users = test_api.users

PREFIX = "/internal/realtime/"
TOKEN = "X-Internal-Token"
KEYS = {
    "chat": {
        "readers": "INTERNAL_TOKEN",
        "peers": "PRESENCE_RPC_KEY",
        "typing-peer": "TYPING_RPC_KEY",
    },
    "chat-read": {
        "readers": "CHAT_READ_READERS_RPC_KEY",
        "peers": "CHAT_READ_PRESENCE_RPC_KEY",
        "typing-peer": "CHAT_READ_TYPING_RPC_KEY",
    },
}
type Clients = dict[str, AsyncClient]


@pytest.fixture(autouse=True)
def enable_saved(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIMPLECHAT_SAVED_MESSAGES", "1")


@pytest.fixture
async def clients(app: Gateway) -> AsyncIterator[Clients]:
    async with AsyncExitStack() as stack:
        yield {
            owner: await stack.enter_async_context(
                AsyncClient(
                    transport=ASGITransport(app=app.apps[owner]), base_url=f"http://{owner}"
                )
            )
            for owner in KEYS
        }


def key(name: str) -> str:
    return os.environ["SIMPLECHAT_" + name]


async def compare(clients: Clients, method: str, expected: object, **body: str) -> None:
    for owner, client in clients.items():
        headers = {TOKEN: key(KEYS[owner][method])}
        result = await client.post(PREFIX + method, headers=headers, json=body)
        assert result.status_code == 200, (owner, method, result.status_code)
        actual = result.json()
        if method == "readers":
            assert isinstance(actual, list) and len(actual) == len(set(actual))
            actual = set(actual)
        assert actual == expected, (owner, method, actual, expected)


def typing(user: Session, chat: Chat) -> dict[str, str]:
    return {
        "account_id": account(user),
        "chat_id": chat["chat_id"],
        "membership_id": chat["membership_id"],
    }


async def test_direct_visibility_after_each_commit(
    clients: Clients, api: AsyncClient, users: tuple[Session, Session]
) -> None:
    alice, bob = users
    left = await open_direct(api, alice, bob)
    right = await open_direct(api, bob, alice)
    chat_id = left["chat_id"]

    async def check(visible: bool) -> None:
        await compare(clients, "readers", {account(alice), account(bob)}, chat_id=chat_id)
        for actor, peer, chat in ((alice, bob, left), (bob, alice, right)):
            expected = {chat_id: account(peer)} if visible else {}
            await compare(clients, "peers", expected, account_id=account(actor))
            await compare(clients, "typing-peer", expected.get(chat_id), **typing(actor, chat))

    await check(False)
    message = await send(api, alice, left, command("First message"))
    await check(True)
    await compare(clients, "typing-peer", None, **typing(alice, right))
    for field in typing(alice, left):
        body = typing(alice, left) | {field: str(uuid4())}
        await compare(clients, "typing-peer", None, **body)

    ab, ba = "blocks/" + account(bob), "blocks/" + account(alice)
    (await api.put(ab, headers=auth(alice))).raise_for_status()
    await check(False)
    (await api.put(ba, headers=auth(bob))).raise_for_status()
    await check(False)
    (await api.delete(ab, headers=auth(alice))).raise_for_status()
    await check(False)
    (await api.delete(ba, headers=auth(bob))).raise_for_status()
    await check(True)

    headers = membership(alice, left)
    (await api.delete("messages/" + message["message_id"], headers=headers)).raise_for_status()
    await check(True)
    for preference in ("archived", "hidden"):
        changed = await api.patch(
            f"chats/{chat_id}/preferences", headers=headers, json={preference: True}
        )
        changed.raise_for_status()
        await check(True)


async def test_group_and_saved_readers(
    clients: Clients, api: AsyncClient, users: tuple[Session, Session]
) -> None:
    alice, bob = users
    room = await group(api, alice)
    chat_id = room["chat_id"]
    base = "chats/" + chat_id
    owner = membership(alice, room)
    await send(api, alice, room, command("Group"))
    await compare(clients, "readers", {account(alice)}, chat_id=chat_id)
    old = await join(api, alice, room, bob)
    await compare(clients, "readers", {account(alice), account(bob)}, chat_id=chat_id)
    for user, member in ((alice, room), (bob, old)):
        await compare(clients, "peers", {}, account_id=account(user))
        await compare(clients, "typing-peer", None, **typing(user, member))
    (await api.delete(base + "/members/" + account(bob), headers=owner)).raise_for_status()
    await compare(clients, "readers", {account(alice)}, chat_id=chat_id)
    new = await join(api, alice, room, bob)
    assert new["membership_id"] != old["membership_id"]
    await compare(clients, "readers", {account(alice), account(bob)}, chat_id=chat_id)
    (await api.post(base + "/leave", headers=membership(bob, new))).raise_for_status()
    await compare(clients, "readers", {account(alice)}, chat_id=chat_id)
    (await api.post(base + "/close", headers=owner)).raise_for_status()
    await compare(clients, "readers", set(), chat_id=chat_id)

    for user in users:
        saved = (await api.post("chats/saved", headers=auth(user))).raise_for_status().json()
        await send(api, user, saved, command("Private"))
        await compare(clients, "readers", {account(user)}, chat_id=saved["chat_id"])
        await compare(clients, "peers", {}, account_id=account(user))
        await compare(clients, "typing-peer", None, **typing(user, saved))


async def test_typing_rechecks_both_memberships(
    clients: Clients,
    api: AsyncClient,
    users: tuple[Session, Session],
    chat_admin: asyncpg.Connection,
) -> None:
    alice, bob = users
    left = await open_direct(api, alice, bob)
    right = await open_direct(api, bob, alice)
    await send(api, alice, left, command("Hello"))
    await compare(clients, "typing-peer", account(bob), **typing(alice, left))
    # The public API never removes a direct membership. Simulate a missing peer
    # and restore it under a new ID to distinguish typing from presence.
    await chat_admin.execute("DELETE FROM memberships WHERE id=$1", UUID(right["membership_id"]))
    await compare(clients, "readers", {account(alice)}, chat_id=left["chat_id"])
    await compare(clients, "peers", {left["chat_id"]: account(bob)}, account_id=account(alice))
    await compare(clients, "peers", {}, account_id=account(bob))
    await compare(clients, "typing-peer", None, **typing(alice, left))
    current = uuid4()
    await chat_admin.execute(
        "INSERT INTO memberships(id, chat_id, account_id) VALUES ($1, $2, $3)",
        current,
        UUID(left["chat_id"]),
        UUID(account(bob)),
    )
    await compare(clients, "typing-peer", None, **typing(bob, right))
    await compare(
        clients,
        "typing-peer",
        account(alice),
        **typing(bob, right | {"membership_id": str(current)}),
    )
    await compare(clients, "typing-peer", account(bob), **typing(alice, left))


async def test_internal_auth_validation_and_gateway(clients: Clients, api: AsyncClient) -> None:
    fields = {
        "readers": ("chat_id",),
        "peers": ("account_id",),
        "typing-peer": ("account_id", "chat_id", "membership_id"),
    }
    names = {name for methods in KEYS.values() for name in methods.values()}
    names.update({"INBOX_RPC_KEY", "CHAT_READ_IDENTITY_RPC_KEY", "CALLS_CHAT_RPC_KEY"})
    for owner, client in clients.items():
        for method, name in KEYS[owner].items():
            path = PREFIX + method
            token = key(name)
            headers = {TOKEN: token}
            valid = {field: str(uuid4()) for field in fields[method]}
            # Use an absolute URL so the gateway sees the exact internal path without /v1.
            gateway = await api.post(f"https://chat.test{path}", headers=headers, json=valid)
            assert gateway.status_code == 404
            wrong = [(), ("",), (token, token), (token, key("INBOX_RPC_KEY"))]
            wrong.extend((key(other),) for other in names if other != name)
            for values in wrong:
                result = await client.post(path, headers=[(TOKEN, v) for v in values], json=valid)
                assert result.status_code == 403 and result.json() == {"code": "forbidden"}
            invalid: list[object] = [[], "bad", {}]
            for field in fields[method]:
                invalid.append({k: v for k, v in valid.items() if k != field})
                invalid.extend(valid | {field: value} for value in (None, 42, "not-a-uuid"))
            for body in invalid:
                result = await client.post(path, headers=headers, json=body)
                assert result.status_code == 422 and result.json() == {"code": "invalid_request"}
            result = await client.post(
                path, headers=headers | {"Content-Type": "application/json"}, content=b"{"
            )
            assert result.status_code == 422 and result.json() == {"code": "invalid_request"}


async def test_empty_result_and_database_failure(
    clients: Clients, chat_admin: asyncpg.Connection
) -> None:
    requests: dict[str, tuple[dict[str, str], object]] = {
        "readers": ({"chat_id": str(uuid4())}, set()),
        "peers": ({"account_id": str(uuid4())}, {}),
        "typing-peer": (
            dict(account_id=str(uuid4()), chat_id=str(uuid4()), membership_id=str(uuid4())),
            None,
        ),
    }
    for method, (body, expected) in requests.items():
        await compare(clients, method, expected, **body)
    await chat_admin.execute("REVOKE SELECT ON memberships FROM sc_chat, sc_chat_read")
    try:
        for method, (body, _) in requests.items():
            for owner, client in clients.items():
                headers = {TOKEN: key(KEYS[owner][method])}
                result = await client.post(PREFIX + method, headers=headers, json=body)
                assert result.status_code == 503 and result.json() == {
                    "code": "service_unavailable"
                }
    finally:
        await chat_admin.execute("GRANT SELECT ON memberships TO sc_chat, sc_chat_read")
    for method, (body, expected) in requests.items():
        await compare(clients, method, expected, **body)

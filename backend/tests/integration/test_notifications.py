"""Transactional APNs outbox. Both the HTTP API and the worker use isolated PostgreSQL."""

import asyncio
import json
from collections.abc import AsyncIterator

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ec import SECP256R1, generate_private_key
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from simplechat.bootstrap.notifications import RemoteAccess
from simplechat.bootstrap.settings import Settings
from simplechat.notifications.infrastructure.apns import APNs
from simplechat.notifications.infrastructure.worker import Database, Lease, claim, deliver
from tests.integration import test_api
from tests.integration.test_api import ADMIN, PASSWORD, Session, auth, open_direct, send_for_read
from tests.integration.test_groups import account, group, join, membership
from tests.integration.test_message_actions import command, send

pytestmark = pytest.mark.integration
api = test_api.api
admin = test_api.admin
users = test_api.users
alice_other_device = test_api.alice_other_device
DEVICE = "notifications/device"
TOKEN = "a4" * 32


class Provider:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.status = 200
        self.apns = APNs(
            "sandbox",
            "ABCDEFGHIJ",
            "1234567890",
            "chat.example",
            generate_private_key(SECP256R1()),
            transport=httpx.MockTransport(self.respond),
        )

    async def respond(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(
            self.status,
            json={"reason": "Unregistered" if self.status == 410 else "ServiceUnavailable"},
        )


@pytest.fixture(autouse=True)
async def provider(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> AsyncIterator[Provider]:
    provider = Provider()

    # Control exactly when a job is claimed so revocation and retries are deterministic.
    async def paused(*args: object) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr("simplechat.bootstrap.notifications.worker", paused)
    disabled = request.node.name == "test_disabled_provider"
    monkeypatch.setattr(APNs, "from_env", staticmethod(lambda: None if disabled else provider.apns))
    try:
        yield provider
    finally:
        await provider.apns.close()


@pytest.fixture
def database(cluster) -> Database:
    return cluster.database("notifications")


async def put(api: httpx.AsyncClient, user: Session, token: str = TOKEN) -> None:
    response = await api.put(DEVICE, headers=auth(user), json={"token": token})
    assert response.status_code == 204


async def take(database: Database) -> Lease:
    lease = await claim(database)
    assert lease is not None
    return lease


async def test_disabled_provider(api: httpx.AsyncClient, admin: Session) -> None:
    reply = await api.put(DEVICE, headers=auth(admin), json={"token": TOKEN})
    assert reply.status_code == 503 and reply.json() == {"code": "push_unavailable"}
    assert (await api.delete(DEVICE, headers=auth(admin))).status_code == 204


async def test_only_authenticated_ios_sessions_register_native_tokens(
    api: httpx.AsyncClient, admin: Session, app: FastAPI
) -> None:
    assert (await api.put(DEVICE, json={"token": TOKEN})).status_code == 401
    for invalid in ("ExpoPushToken[test]", TOKEN + "0", "ff", "a" * 514, " " + TOKEN):
        response = await api.put(DEVICE, headers=auth(admin), json={"token": invalid})
        assert response.status_code == 422 and response.json() == {"code": "invalid_request"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://chat.test/v1/",
        headers={
            "X-SimpleChat-Client": "web",
            "Origin": "https://chat.test",
            "X-CSRF-Protection": "1",
        },
    ) as web:
        session = (await web.post("sessions", json=ADMIN)).raise_for_status().json()
        web.headers["X-Session-Id"] = session["session_id"]
        response = await web.put(DEVICE, json={"token": TOKEN})
        assert response.status_code == 403 and response.json() == {"code": "forbidden"}


async def test_one_neutral_push_per_recipient_not_author_replay_or_edit(
    api: httpx.AsyncClient,
    users: tuple[Session, Session],
    alice_other_device: Session,
    provider: Provider,
    database: Database,
    settings: Settings,
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    peer = await open_direct(api, boris, alice)
    await put(api, alice, "ff" * 24)
    await put(api, alice_other_device, "ef" * 32)
    await put(api, boris, TOKEN.upper())
    body = command("Private message")
    sent = await send(api, alice, chat, body)
    await put(api, boris)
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
    lease = await take(database)
    assert await claim(database) is None
    await deliver(database, provider.apns, AESGCM(settings.push_key), lease, RemoteAccess())
    [request] = provider.requests
    assert request.url.path == f"/3/device/{TOKEN}"
    assert json.loads(request.content) == {
        "aps": {"alert": {"body": "Новое сообщение"}, "sound": "default"},
        "kind": "message",
        "chat_id": chat["chat_id"],
        "membership_id": peer["membership_id"],
    }
    assert await claim(database) is None


@pytest.mark.parametrize(
    "change", ["mute", "delete", "read", "logout", "expire", "block", "rebind", "detach", "rotate"]
)
async def test_last_moment_recheck(
    identity_engine: AsyncEngine,
    change: str,
    api: httpx.AsyncClient,
    users: tuple[Session, Session],
    provider: Provider,
    database: Database,
    settings: Settings,
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    peer = await open_direct(api, boris, alice)
    await put(api, boris)
    sent = await send(api, alice, chat, command("message"))
    lease = await take(database)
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
    elif change == "logout":
        (
            await api.delete(f"sessions/{boris['session_id']}", headers=auth(boris))
        ).raise_for_status()
    elif change == "expire":
        async with identity_engine.begin() as db:
            await db.execute(
                text(
                    "UPDATE sessions SET last_user_activity_at=now()-interval '2160 hours' WHERE id=:sid"
                ),
                {"sid": boris["session_id"]},
            )
    elif change == "block":
        (await api.put("blocks/" + account(alice), headers=auth(boris))).raise_for_status()
    elif change == "detach":
        (await api.delete(DEVICE, headers=auth(boris))).raise_for_status()
    elif change == "rotate":
        await put(api, boris, "ab" * 32)
    elif change == "rebind":
        await put(api, alice)
        (await api.delete(DEVICE, headers=auth(boris))).raise_for_status()
    await deliver(database, provider.apns, AESGCM(settings.push_key), lease, RemoteAccess())
    assert not provider.requests
    async with database.begin() as db:
        assert await db.scalar(text("SELECT count(*) FROM push_jobs")) == 0
        if change in {"detach", "logout"}:
            assert await db.scalar(text("SELECT count(*) FROM push_devices")) == 0
    if change == "rebind":
        await send_for_read(api, boris, peer)
        await deliver(
            database, provider.apns, AESGCM(settings.push_key), await take(database), RemoteAccess()
        )
        [request] = provider.requests
        assert json.loads(request.content)["membership_id"] == chat["membership_id"]


async def test_rejoined_member_does_not_get_old_push(
    api: httpx.AsyncClient,
    users: tuple[Session, Session],
    provider: Provider,
    database: Database,
    settings: Settings,
) -> None:
    alice, boris = users
    chat = await group(api, alice)
    first = await join(api, alice, chat, boris)
    await put(api, boris)
    await send_for_read(api, alice, chat)
    lease = await take(database)
    (
        await api.delete(
            f"chats/{chat['chat_id']}/members/{account(boris)}", headers=membership(alice, chat)
        )
    ).raise_for_status()
    second = await join(api, alice, chat, boris)
    assert second["membership_id"] != first["membership_id"]
    await deliver(database, provider.apns, AESGCM(settings.push_key), lease, RemoteAccess())
    assert not provider.requests
    await send_for_read(api, alice, chat)
    await deliver(
        database, provider.apns, AESGCM(settings.push_key), await take(database), RemoteAccess()
    )
    [request] = provider.requests
    assert json.loads(request.content)["membership_id"] == second["membership_id"]


async def test_security_push_for_new_session_even_when_muted(
    api: httpx.AsyncClient,
    users: tuple[Session, Session],
    provider: Provider,
    database: Database,
    settings: Settings,
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    peer = await open_direct(api, boris, alice)
    await put(api, boris)
    (
        await api.patch(
            f"chats/{chat['chat_id']}/preferences",
            headers=membership(boris, peer),
            json={"muted": True},
        )
    ).raise_for_status()
    await send_for_read(api, alice, chat)
    assert await claim(database) is None
    (
        await api.post("sessions", json={"login": "private_boris", "password": PASSWORD})
    ).raise_for_status()
    event = (
        (await api.get("security/events", headers=auth(boris)))
        .raise_for_status()
        .json()["items"][0]
    )
    assert event["kind"] == "login" and event["important"]
    await deliver(
        database, provider.apns, AESGCM(settings.push_key), await take(database), RemoteAccess()
    )
    [request] = provider.requests
    assert json.loads(request.content) == {
        "aps": {"alert": {"body": "Новый вход в SimpleChat"}, "sound": "default"},
        "kind": "security",
        "event_id": event["id"],
    }


async def test_expired_last_attempt_does_not_hide_next_ready_job(api, users, database):
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    await put(api, boris)
    await send_for_read(api, alice, chat)
    async with database.begin() as db:
        exhausted = await db.scalar(
            text(
                "UPDATE push_jobs SET attempts=5, available_at=now()-interval '1 minute' RETURNING id"
            )
        )
    assert exhausted is not None
    await send_for_read(api, alice, chat)
    assert (await take(database)).job_id != exhausted
    async with database() as db:
        assert await db.scalar(
            text(
                "SELECT failed_at IS NOT NULL AND last_error='lease_expired' FROM push_jobs WHERE id=:id"
            ),
            {"id": exhausted},
        )


async def test_crash_reclaim_delayed_retry_and_inactive_token_cleanup(
    api: httpx.AsyncClient,
    users: tuple[Session, Session],
    provider: Provider,
    database: Database,
    settings: Settings,
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    await put(api, boris)
    await send_for_read(api, alice, chat)
    claims = await asyncio.gather(claim(database), claim(database))
    [crashed] = [lease for lease in claims if lease]
    async with database.begin() as db:
        await db.execute(text("UPDATE push_jobs SET available_at=now()"))
    lease = await take(database)
    assert lease.job_id == crashed.job_id and lease.lease_id != crashed.lease_id
    await deliver(database, provider.apns, AESGCM(settings.push_key), crashed, RemoteAccess())
    assert not provider.requests
    provider.status = 503
    await deliver(database, provider.apns, AESGCM(settings.push_key), lease, RemoteAccess())
    assert await claim(database) is None
    async with database.begin() as db:
        assert await db.scalar(
            text(
                "SELECT attempts=2 AND last_error='apns_503' AND available_at>=now()+interval '15 minutes' FROM push_jobs"
            )
        )
        await db.execute(text("UPDATE push_jobs SET available_at=now()"))
    provider.status = 200
    await deliver(
        database, provider.apns, AESGCM(settings.push_key), await take(database), RemoteAccess()
    )
    assert [r.headers["apns-id"] for r in provider.requests] == [str(lease.job_id)] * 2
    await send_for_read(api, alice, chat)
    await send_for_read(api, alice, chat)
    provider.status = 410
    await deliver(
        database, provider.apns, AESGCM(settings.push_key), await take(database), RemoteAccess()
    )
    async with database.begin() as db:
        assert await db.scalar(text("SELECT count(*) FROM push_devices")) == 0
        assert await db.scalar(text("SELECT count(*) FROM push_jobs")) == 0


async def test_retry_budget_and_operator_requeue(
    api: httpx.AsyncClient,
    users: tuple[Session, Session],
    provider: Provider,
    database: Database,
    settings: Settings,
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    await put(api, boris)
    await send_for_read(api, alice, chat)
    provider.status = 429
    for attempt in range(1, 6):
        lease = await take(database)
        assert lease.attempt == attempt
        await deliver(database, provider.apns, AESGCM(settings.push_key), lease, RemoteAccess())
        async with database.begin() as db:
            if attempt < 5:
                assert await db.scalar(
                    text("SELECT failed_at IS NULL AND available_at>now() FROM push_jobs")
                )
            await db.execute(text("UPDATE push_jobs SET available_at=now()"))
    assert await claim(database) is None
    async with database.begin() as db:
        assert await db.scalar(
            text(
                "SELECT attempts=5 AND last_error='apns_429' AND failed_at IS NOT NULL FROM push_jobs"
            )
        )
        await db.execute(
            text(
                "UPDATE push_jobs SET failed_at=NULL,attempts=0,last_error=NULL,available_at=now() WHERE id=:id AND failed_at IS NOT NULL"
            ),
            {"id": lease.job_id},
        )
    provider.status = 200
    await deliver(
        database, provider.apns, AESGCM(settings.push_key), await take(database), RemoteAccess()
    )
    assert len(provider.requests) == 6 and await claim(database) is None


async def test_outbox_rolls_back_with_message(
    engine: AsyncEngine,
    api: httpx.AsyncClient,
    users: tuple[Session, Session],
    monkeypatch: pytest.MonkeyPatch,
    database: Database,
) -> None:
    from simplechat.bootstrap.journal import ServiceJournal

    alice, boris = users
    chat = await open_direct(api, alice, boris)
    await put(api, boris)

    async def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("forced rollback")

    monkeypatch.setattr(ServiceJournal, "append", fail)
    with pytest.raises(RuntimeError, match="forced rollback"):
        await send_for_read(api, alice, chat)
    async with database.begin() as db:
        assert await db.scalar(text("SELECT count(*) FROM push_jobs")) == 0
    async with engine.connect() as chat:
        assert await chat.scalar(text("SELECT count(*) FROM messages")) == 0
        assert await chat.scalar(text("SELECT count(*) FROM service_outbox")) == 0

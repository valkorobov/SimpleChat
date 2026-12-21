"""Split notification commands, isolated HTTP read models and a fake APNs provider."""

import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from simplechat.bootstrap import notifications as push
from simplechat.bootstrap.services import Services
from simplechat.bootstrap.settings import Settings
from simplechat.bootstrap.transport import Event, Outbox, apply_once
from simplechat.messaging.application.ports.inbound import SendMessage
from simplechat.notifications.infrastructure.worker import Database, claim, deliver
from simplechat.shared.errors import AppError
from tests.integration import test_api
from tests.integration.test_api import Session, open_direct
from tests.integration.test_groups import account, group, join, membership
from tests.integration.test_notifications import TOKEN, Provider, take

pytestmark = pytest.mark.integration
api = test_api.api
admin = test_api.admin
users = test_api.users


@pytest.fixture
def database(cluster) -> Database:
    return cluster.database("notifications")


async def register(db: Database, user: Session, settings: Settings, token: str = TOKEN) -> None:
    principal = SimpleNamespace(
        account_id=UUID(user["profile"]["account_id"]),
        session_id=UUID(user["session_id"]),
        client="ios",
        generation=1,
    )
    async with db.begin() as session:
        await push.store(session, settings.push_key).bind(principal, bytes.fromhex(token))


async def session_count(db: Database) -> int:
    async with db() as session:
        return await session.scalar(text("SELECT count(*) FROM push_devices"))


async def command(db: Database, kind: str) -> Event:
    async with db.begin() as session:
        [row] = await session.scalars(select(Outbox).where(Outbox.kind == kind))
        return Event(row.event_id, row.topic, row.key, row.kind, row.payload, row.created_at)


@pytest.mark.parametrize(
    "change", ["none", "reassign", "mute", "outage", "expire", "rejoin", "revoked"]
)
async def test_chat_command(
    cluster,
    engine: AsyncEngine,
    database: Database,
    api: httpx.AsyncClient,
    users: tuple[Session, Session],
    settings: Settings,
    change: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alice, boris = users
    if change == "rejoin":
        chat = await group(api, alice)
        peer = await join(api, alice, chat, boris)
    else:
        chat = await open_direct(api, alice, boris)
        peer = await open_direct(api, boris, alice)
    await register(database, boris, settings)
    async with engine.begin() as conn:
        await conn.execute(text("SET LOCAL simplechat.service='chat'"))
        async with AsyncSession(conn) as session:
            await Services(session, cluster.config("chat")).messaging.send(
                SendMessage(
                    UUID(alice["profile"]["account_id"]),
                    UUID(chat["chat_id"]),
                    UUID(chat["membership_id"]),
                    uuid4(),
                    "private message",
                )
            )
    event = await command(cluster.database("chat"), "push.message")
    async with database() as session:
        assert await session.scalar(text("SELECT count(*) FROM push_jobs")) == 0
    assert set(event.payload) == {"membership_id", "message_id"}
    assert event.payload["membership_id"] == peer["membership_id"]
    # A refresh preserves the original binding. A different token does not.
    await register(database, boris, settings, "13" * 32 if change == "reassign" else TOKEN)
    await apply_once(database, "notifications.v1", push.handle, event)
    if change == "reassign":
        assert await claim(database) is None
        return
    lease = await take(database)
    if change == "mute":
        async with engine.begin() as session:
            await session.execute(text("UPDATE memberships SET muted=true"))
    elif change == "rejoin":
        path = f"chats/{chat['chat_id']}/members/{account(boris)}"
        (await api.delete(path, headers=membership(alice, chat))).raise_for_status()
        current = await join(api, alice, chat, boris)
        assert current["membership_id"] != event.payload["membership_id"]
    elif change == "revoked":
        # Revocation must prevent a send even if its Kafka event is delayed.
        async with cluster.engines["identity"].begin() as db:
            await db.execute(
                text("UPDATE sessions SET revoked_at=now() WHERE id=:sid"),
                {"sid": boris["session_id"]},
            )
            assert await session_count(database) == 1
    elif change == "expire":
        async with cluster.engines["identity"].begin() as session:
            await session.execute(
                text("UPDATE sessions SET last_user_activity_at=now()-interval '2160 hours'")
            )
        await push.prune(database)
        async with database.begin() as session:
            assert await session.scalar(text("SELECT count(*) FROM push_devices")) == 0
    elif change == "outage":

        async def offline(*args: object) -> None:
            raise AppError("service_unavailable", 503)

        monkeypatch.setattr(push, "post", offline)
    provider = Provider()
    try:
        await deliver(
            database, provider.apns, AESGCM(settings.push_key), lease, push.RemoteAccess()
        )
    finally:
        await provider.apns.close()
    if change == "none":
        [request] = provider.requests
        assert json.loads(request.content)["chat_id"] == chat["chat_id"]
    else:
        assert not provider.requests
    if change == "outage":
        async with database.begin() as session:
            assert await session.scalar(
                text("""
                    SELECT last_error='access_unavailable' AND failed_at IS NULL
                    AND available_at>now() FROM push_jobs
                """)
            )
    # Replaying after delivery (when the unique push_jobs row is gone) is safe.
    await apply_once(database, "notifications.v1", push.handle, event)
    assert await claim(database) is None


async def test_security_command_and_revocation(
    cluster, database: Database, users: tuple[Session, Session], settings: Settings
) -> None:
    _, boris = users
    await register(database, boris, settings)
    async with cluster.engines["identity"].begin() as db:
        await db.execute(
            text("""
                INSERT INTO security_events(account_id, kind, created_at, device_name, count, important)
                VALUES (:account, 'login', now(), 'iPhone', 1, true)
            """),
            {"account": boris["profile"]["account_id"]},
        )
    event = await command(cluster.database("identity"), "push.security")
    await apply_once(database, "notifications.v1", push.handle, event)
    provider = Provider()
    try:
        await deliver(
            database,
            provider.apns,
            AESGCM(settings.push_key),
            await take(database),
            push.RemoteAccess(),
        )
    finally:
        await provider.apns.close()
    [request] = provider.requests
    assert json.loads(request.content)["event_id"] == event.payload["security_event_id"]
    async with cluster.engines["identity"].begin() as db:
        await db.execute(
            text("UPDATE sessions SET revoked_at=now() WHERE id=:sid"),
            {"sid": boris["session_id"]},
        )
        assert await session_count(database) == 1
    revoke = await command(cluster.database("identity"), "session.revoked")
    await apply_once(database, "notifications.v1", push.handle, revoke)
    async with database.begin() as db:
        assert await db.scalar(text("SELECT count(*) FROM push_devices")) == 0
    with pytest.raises(AppError, match="unauthorized"):
        await register(database, boris, settings)

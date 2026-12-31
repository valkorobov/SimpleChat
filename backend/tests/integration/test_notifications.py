"""Public requests hit the Go binary. Kafka delivery is tested in the Compose suite."""

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from tests.integration import test_api
from tests.integration.test_api import ADMIN, Session, auth, open_direct
from tests.integration.test_groups import membership
from tests.integration.test_message_actions import command

Database = async_sessionmaker
pytestmark = pytest.mark.integration
api = test_api.api
admin = test_api.admin
users = test_api.users
alice_other_device = test_api.alice_other_device
DEVICE = "notifications/device"
TOKEN = "a4" * 32


@pytest.fixture
def database(cluster) -> Database:
    return cluster.database("notifications")


async def put(api: httpx.AsyncClient, user: Session, token: str = TOKEN) -> None:
    response = await api.put(DEVICE, headers=auth(user), json={"token": token})
    assert response.status_code == 204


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


async def test_outbox_rolls_back_with_message(
    engine: AsyncEngine,
    api: httpx.AsyncClient,
    users: tuple[Session, Session],
    chat_admin,
    database: Database,
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)

    async with test_api.fail_after_journal_insert(chat_admin):
        response = await api.post(
            f"chats/{chat['chat_id']}/messages",
            headers=membership(alice, chat),
            json=command("hello"),
        )
        assert response.status_code == 503 and response.json() == {"code": "service_unavailable"}
    async with database.begin() as db:
        assert await db.scalar(text("SELECT count(*) FROM push_jobs")) == 0
    async with engine.connect() as chat:
        assert await chat.scalar(text("SELECT count(*) FROM messages")) == 0
        assert await chat.scalar(text("SELECT count(*) FROM service_outbox")) == 0

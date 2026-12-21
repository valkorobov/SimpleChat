import secrets
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from simplechat.bootstrap.services import Services
from simplechat.bootstrap.settings import Settings
from simplechat.identity.infrastructure.persistence.sessions import SqlSessionStore
from simplechat.shared.runtime import SystemClock

pytestmark = pytest.mark.integration


async def test_demo_invites_and_credential_retention(
    identity_engine: AsyncEngine, settings: Settings
) -> None:
    async with AsyncSession(identity_engine, expire_on_commit=False) as session:
        graph = Services(session, settings)
        codes = [
            item.code
            for _ in range(2)
            for item in await graph.accounts.demo_invites(secrets.token_urlsafe(32))
        ]
        assert len(set(codes)) == 4
        profile = await graph.accounts.register(
            codes[0], "private_demo", secrets.token_urlsafe(32), "public_demo", "Демо"
        )
        pair = await graph.sessions.create(profile.account_id, "web")
        fresh = await graph.sessions.refresh(pair.refresh_token, "web", uuid4())
        active = await graph.sessions.resolve(fresh.access_token, "web")
        await graph.sessions.ticket(active)
        async with session.begin():
            assert await session.scalar(text("SELECT count(*) FROM accounts WHERE is_admin")) == 1
            for table in ("ws_tickets", "refresh_operations"):
                assert await session.scalar(text(f"SELECT count(*) FROM {table}")) == 1
            await SqlSessionStore(session).cleanup(SystemClock().now() + timedelta(seconds=31))
            for table in ("ws_tickets", "refresh_operations"):
                assert await session.scalar(text(f"SELECT count(*) FROM {table}")) == 0
        assert await graph.sessions.resolve(fresh.access_token, "web") == active

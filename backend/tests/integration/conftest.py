"""A separate PostgreSQL database per test, including under pytest-xdist."""

import os
import secrets
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from simplechat.bootstrap.services import Services
from simplechat.bootstrap.settings import Settings
from simplechat.main import create_app


@pytest.fixture
async def settings() -> AsyncIterator[Settings]:
    source = os.environ.get("SIMPLECHAT_TEST_DATABASE_URL")
    if not source:
        pytest.skip("Set SIMPLECHAT_TEST_DATABASE_URL to run PostgreSQL integration tests")

    # Never run DDL, migrations or test queries against the configured app database.
    server = make_url(source)
    assert server.drivername == "postgresql+asyncpg"
    if {"dbname", "database", "dsn"} & server.query.keys():
        pytest.fail("Specify the test database only in the URL path")
    name = f"simplechat_test_{uuid4().hex}"
    maintenance = server.set(drivername="postgresql", database="postgres")
    admin = await asyncpg.connect(maintenance.render_as_string(hide_password=False))
    try:
        await admin.execute(f'CREATE DATABASE "{name}" TEMPLATE template0')
        try:
            await admin.execute(f'REVOKE ALL ON DATABASE "{name}" FROM PUBLIC')
            yield Settings(
                database_url=server.set(database=name).render_as_string(hide_password=False),
                refresh_key=secrets.token_bytes(32),
                web_origin="https://chat.test",
            )
        finally:
            # Drop only after CREATE succeeded, and only the UUID generated above.
            await admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
    finally:
        await admin.close()


@pytest.fixture
def alembic_config() -> Config:
    return Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))


@pytest.fixture
async def engine(settings: Settings, alembic_config: Config) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(settings.database_url)

    def upgrade(connection: Connection) -> None:
        alembic_config.attributes["connection"] = connection
        command.upgrade(alembic_config, "head")

    try:
        async with engine.begin() as connection:
            await connection.run_sync(upgrade)
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
async def app(engine: AsyncEngine, settings: Settings) -> AsyncIterator[FastAPI]:
    async with AsyncSession(engine) as session:
        await Services(session, settings).accounts.bootstrap_admin(
            "private_admin", "password-for-test", "admin", "Администратор"
        )
    application = create_app(settings)
    async with application.router.lifespan_context(application):
        yield application

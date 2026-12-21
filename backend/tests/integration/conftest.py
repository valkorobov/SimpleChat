"""Isolate every service per test. Only legacy migration tests share one schema."""

import os
import secrets
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from simplechat.bootstrap import databases
from simplechat.bootstrap.services import Services
from simplechat.bootstrap.settings import Settings
from tests.integration.stack import Cluster, gateway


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
                service="identity",
                push_key=secrets.token_bytes(32),
                redis_url=os.getenv("SIMPLECHAT_TEST_REDIS_URL", ""),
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
async def legacy_engine(settings: Settings, alembic_config: Config) -> AsyncIterator[AsyncEngine]:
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
async def cluster(settings: Settings):
    server = make_url(settings.database_url)
    name = server.database
    admin = await asyncpg.connect(
        server.set(drivername="postgresql").render_as_string(hide_password=False)
    )
    instances = {}
    try:
        async with AsyncExitStack() as stack:
            for owner in databases.TABLES:
                db = f"{name}_{owner}"
                await admin.execute(f'CREATE DATABASE "{db}" TEMPLATE template0')
                stack.push_async_callback(admin.execute, f'DROP DATABASE "{db}" WITH (FORCE)')
                await admin.execute(f'REVOKE ALL ON DATABASE "{db}" FROM PUBLIC')
                address = server.set(database=db)
                conn = await asyncpg.connect(
                    address.set(drivername="postgresql").render_as_string(hide_password=False)
                )
                try:
                    async with conn.transaction():
                        await databases._schema(conn, owner, False)
                finally:
                    await conn.close()
                await admin.execute(
                    f"""ALTER DATABASE "{db}" SET simplechat.service TO '{owner}'"""
                )
                engine = create_async_engine(address, hide_parameters=True)
                stack.push_async_callback(engine.dispose)
                instances[owner] = engine
            yield Cluster(settings, instances)
    finally:
        await admin.close()


@pytest.fixture
def engine(cluster: Cluster) -> AsyncEngine:
    return cluster.engines["chat"]


@pytest.fixture
def identity_engine(cluster: Cluster) -> AsyncEngine:
    return cluster.engines["identity"]


@pytest.fixture
def realtime_engine(cluster: Cluster) -> AsyncEngine:
    return cluster.engines["realtime"]


@pytest.fixture
async def app(cluster: Cluster, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[FastAPI]:
    async with AsyncSession(cluster.engines["identity"]) as session:
        await Services(session, cluster.config("identity")).accounts.bootstrap_admin(
            "private_admin", "password-for-test", "admin", "Администратор"
        )
    async with gateway(cluster, monkeypatch) as application:
        yield application

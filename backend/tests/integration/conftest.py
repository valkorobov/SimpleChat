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
    go = os.getenv("SIMPLECHAT_TEST_CHAT_READ_GO") or os.getenv("SIMPLECHAT_TEST_CHAT_WRITE_GO")
    if go and not (source and os.getenv("SIMPLECHAT_TEST_REDIS_URL")):
        pytest.fail(
            "The Go comparison requires SIMPLECHAT_TEST_DATABASE_URL and SIMPLECHAT_TEST_REDIS_URL"
        )
    if not source:
        pytest.skip("Set SIMPLECHAT_TEST_DATABASE_URL to run PostgreSQL integration tests")

    # Never run DDL, migrations or test queries against the configured app database.
    server = make_url(source)
    assert server.drivername == "postgresql+asyncpg"
    if go:
        # The binary checks the actual login and DB name. Only opt in on an
        # isolated, local PostgreSQL instance and run this suite sequentially.
        if server.host not in ("127.0.0.1", "::1") or server.database != "postgres" or server.query:
            pytest.fail("The Go comparison needs an isolated loopback /postgres test server")
    if {"dbname", "database", "dsn"} & server.query.keys():
        pytest.fail("Specify the test database only in the URL path")
    name = f"simplechat_test_{uuid4().hex}"
    maintenance = server.set(drivername="postgresql", database="postgres")
    admin = await asyncpg.connect(maintenance.render_as_string(hide_password=False))
    try:
        if go and await admin.fetchval("""
            SELECT EXISTS(SELECT FROM pg_database WHERE datname='chat_db')
                OR EXISTS(SELECT FROM pg_roles WHERE rolname IN ('sc_chat_read','sc_chat_write','sc_chat'))
        """):
            pytest.fail("Refusing to reuse chat_db or Chat logins on the Go test server")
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
async def cluster(settings: Settings, monkeypatch: pytest.MonkeyPatch):
    server = make_url(settings.database_url)
    name = server.database
    admin = await asyncpg.connect(
        server.set(drivername="postgresql").render_as_string(hide_password=False)
    )
    instances = {}
    go_reader_url = go_writer_url = None
    read = os.getenv("SIMPLECHAT_TEST_CHAT_READ_GO")
    write = os.getenv("SIMPLECHAT_TEST_CHAT_WRITE_GO")
    go = read or write
    try:
        async with AsyncExitStack() as stack:
            if go:
                # Create first so even concurrent test runs cannot reuse another
                # login. Drop the role last, after all database grants are gone.
                roles = ["sc_chat_read"] if read else []
                if write:
                    roles.extend(["sc_chat_write", "sc_chat"])
                for role in roles:
                    await admin.execute(f"CREATE ROLE {role} LOGIN")
                    stack.push_async_callback(admin.execute, f"DROP ROLE {role}")
            for owner in databases.TABLES:
                db = f"{name}_{owner}"
                if owner == "chat" and go:
                    db = "chat_db"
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
                        if owner == "chat" and read:
                            password = secrets.token_hex(32)
                            await databases._grant_chat_read(conn, password)
                            go_reader_url = address.set(
                                drivername="postgresql", username="sc_chat_read", password=password
                            ).render_as_string(hide_password=False)
                        if owner == "chat" and write:
                            password = secrets.token_hex(32)
                            await databases._grant_chat_write(conn, password)
                            go_writer_url = address.set(
                                drivername="postgresql", username="sc_chat_write", password=password
                            ).render_as_string(hide_password=False)
                            # Use the real publisher login so RLS and trigger ownership
                            # are exercised by the same broker as the Python writer.
                            password = secrets.token_hex(32)
                            monkeypatch.setenv("SIMPLECHAT_CHAT_PASSWORD", password)
                            await databases._grant(conn, "chat")
                            address = address.set(username="sc_chat", password=password)
                finally:
                    await conn.close()
                await admin.execute(
                    f"""ALTER DATABASE "{db}" SET simplechat.service TO '{owner}'"""
                )
                engine = create_async_engine(address, hide_parameters=True)
                stack.push_async_callback(engine.dispose)
                instances[owner] = engine
            yield Cluster(settings, instances, go_reader_url, go_writer_url)
    finally:
        await admin.close()


@pytest.fixture
async def chat_admin(settings: Settings, cluster: Cluster):
    """Only for fault injection in the DB just provisioned by this fixture."""
    database = cluster.engines["chat"].url.database
    url = make_url(settings.database_url).set(drivername="postgresql", database=database)
    conn = await asyncpg.connect(url.render_as_string(hide_password=False))
    try:
        yield conn
    finally:
        await conn.close()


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

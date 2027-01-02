"""Isolate every service per test. Only legacy migration tests share one schema."""

import os
import secrets
import subprocess
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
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
    # The Go services validate database names and logins at startup. Never
    # provision these fixed names on the application server.
    if (
        server.host not in ("127.0.0.1", "::1", "test-db")
        or server.database != "postgres"
        or server.query
    ):
        pytest.fail("Use an isolated loopback or Compose test-db server with /postgres")
    name = f"simplechat_test_{uuid4().hex}"
    maintenance = server.set(drivername="postgresql", database="postgres")
    admin = await asyncpg.connect(maintenance.render_as_string(hide_password=False))
    try:
        if await admin.fetchval("""
            SELECT EXISTS(SELECT FROM pg_database WHERE datname IN ('identity_db','chat_db','notifications_db','profile_db','inbox_db','realtime_db','media_db'))
                OR EXISTS(SELECT FROM pg_roles WHERE rolname IN
                    ('sc_chat_read','sc_chat_write','sc_chat','sc_session','sc_notifications','sc_profile','sc_inbox','sc_realtime','sc_media'))
        """):
            pytest.fail("Refusing to reuse service databases or logins on the test server")
        await admin.execute(f'CREATE DATABASE "{name}" TEMPLATE template0')
        try:
            await admin.execute(f'REVOKE ALL ON DATABASE "{name}" FROM PUBLIC')
            yield Settings(
                database_url=server.set(database=name).render_as_string(hide_password=False),
                refresh_key=secrets.token_bytes(32),
                service="identity",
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
    go_reader_url = go_writer_url = go_session_url = None
    go_urls = {}
    read = os.getenv("SIMPLECHAT_TEST_CHAT_READ_GO")
    try:
        async with AsyncExitStack() as stack:
            # Register cleanup only after creating each role ourselves. A
            # concurrent run fails before it can touch another test database.
            go_owners = ("notifications", "profile", "inbox", "realtime", "media")
            roles = ["sc_chat_write", "sc_chat", *("sc_" + owner for owner in go_owners)]
            if read:
                roles.append("sc_chat_read")
            roles.append("sc_session")
            for role in roles:
                await admin.execute(f"CREATE ROLE {role} LOGIN")
                stack.push_async_callback(admin.execute, f"DROP ROLE {role}")
            for owner in databases.TABLES:
                db = f"{name}_{owner}"
                if owner == "chat" or owner in go_owners:
                    db = f"{owner}_db"
                elif owner == "identity":
                    db = "identity_db"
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
                        if owner in go_owners:
                            password = secrets.token_hex(32)
                            monkeypatch.setenv(f"SIMPLECHAT_{owner.upper()}_PASSWORD", password)
                            await databases._grant(conn, owner)
                            go_urls[owner] = address.set(
                                drivername="postgresql",
                                username=f"sc_{owner}",
                                password=password,
                            ).render_as_string(hide_password=False)
                            if owner == "media":
                                # The test broker reads the worker's outbox using
                                # exactly the same RLS policy as the Go publisher.
                                address = address.set(username="sc_media", password=password)
                        if owner == "identity":
                            password = secrets.token_hex(32)
                            await databases._grant_session(conn, password)
                            go_session_url = address.set(
                                drivername="postgresql", username="sc_session", password=password
                            ).render_as_string(hide_password=False)
                        if owner == "chat" and read:
                            password = secrets.token_hex(32)
                            await databases._grant_chat_read(conn, password)
                            go_reader_url = address.set(
                                drivername="postgresql", username="sc_chat_read", password=password
                            ).render_as_string(hide_password=False)
                        if owner == "chat":
                            password = secrets.token_hex(32)
                            await databases._grant_chat_write(conn, password)
                            go_writer_url = address.set(
                                drivername="postgresql", username="sc_chat_write", password=password
                            ).render_as_string(hide_password=False)
                            # The Python publisher drains rows committed by Go.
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
            assert go_writer_url
            yield Cluster(
                settings,
                instances,
                go_reader_url,
                go_writer_url,
                go_session_url,
                go_notifications_url=go_urls["notifications"],
                go_profile_url=go_urls["profile"],
                go_inbox_url=go_urls["inbox"],
                go_presence_url=go_urls["realtime"],
                go_media_url=go_urls["media"],
            )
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


@pytest.fixture(scope="session")
def go_binaries(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    """Use a prebuilt executable in CI and Compose, or build once for local pytest."""
    if not os.getenv("SIMPLECHAT_TEST_DATABASE_URL") or not os.getenv("SIMPLECHAT_TEST_REDIS_URL"):
        pytest.skip("Set SIMPLECHAT_TEST_DATABASE_URL and SIMPLECHAT_TEST_REDIS_URL for API tests")
    binaries = {}
    folder = tmp_path_factory.mktemp("binaries")
    for service in (
        "chat-write",
        "notifications",
        "profile",
        "inbox",
        "presence",
        "session",
        "realtime",
    ):
        name = "SIMPLECHAT_TEST_" + service.replace("-", "_").upper() + "_GO"
        # Setting TEST_SESSION_GO also selects Go for ordinary HTTP calls.
        # WSS always needs Go Session, independently of that HTTP test matrix.
        executable = os.getenv(name)
        if service == "session":
            name = "SIMPLECHAT_TEST_WSS_SESSION_GO"
            executable = os.getenv(name) or executable
        if executable:
            binaries[name] = executable
            continue
        output = folder / service
        subprocess.run(
            ["go", "build", "-mod=readonly", "-o", str(output), "./cmd/" + service],
            cwd=Path(__file__).resolve().parents[2] / (service + "-go"),
            check=True,
        )
        binaries[name] = str(output)
    if os.getenv("SIMPLECHAT_TEST_S3") or os.getenv("SIMPLECHAT_TEST_RESTORE") == "1":
        name = "SIMPLECHAT_TEST_MEDIA_GO"
        executable = os.getenv(name)
        if not executable:
            executable = str(folder / "media-test")
            subprocess.run(
                ["go", "test", "-mod=readonly", "-c", "-o", executable, "./internal/events"],
                cwd=Path(__file__).resolve().parents[2] / "media-go",
                check=True,
            )
        binaries[name] = executable
    return binaries


@pytest.fixture
def registration_keys(tmp_path, request):
    """Disposable keys for registration-only tests. No due jobs or outgoing calls."""
    for name in ("test.p8", "current.pem"):
        key = ec.generate_private_key(ec.SECP256R1())
        (tmp_path / name).write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    return {
        "SIMPLECHAT_APNS_KEY_FILE": str(tmp_path / "test.p8"),
        "SIMPLECHAT_APNS_ENVIRONMENT": "sandbox",
        "SIMPLECHAT_APNS_TEAM_ID": "TESTTEAM00",
        "SIMPLECHAT_APNS_KEY_ID": "TESTKEY000",
        "SIMPLECHAT_APNS_BUNDLE_ID": "org.example.app",
        "SIMPLECHAT_WEB_PUSH_MODE": "on",
        "SIMPLECHAT_WEB_PUSH_SUBJECT": "mailto:test@chat.test",
        "SIMPLECHAT_WEB_PUSH_KEYS_DIR": str(tmp_path),
        "SIMPLECHAT_WEB_PUSH_KEY_ID": "current",
        "SIMPLECHAT_WEB_PUSH_ENABLED_SINCE": "2025-01-01T00:00:00Z",
        "SIMPLECHAT_CALLS": "1",
        "SIMPLECHAT_WEB_CALL_PUSH": "1" if getattr(request, "param", None) == "calls" else "0",
    }


@pytest.fixture
async def app(
    cluster: Cluster,
    monkeypatch: pytest.MonkeyPatch,
    go_binaries: dict[str, str],
    request: pytest.FixtureRequest,
) -> AsyncIterator[FastAPI]:
    for key, path in go_binaries.items():
        monkeypatch.setenv(key, path)
    if "registration_keys" in request.fixturenames:
        cluster.registration_env = request.getfixturevalue("registration_keys")
    async with AsyncSession(cluster.engines["identity"]) as session:
        await Services(session, cluster.config("identity")).accounts.bootstrap_admin(
            "private_admin", "password-for-test", "admin", "Администратор"
        )
    async with gateway(cluster, monkeypatch) as application:
        yield application

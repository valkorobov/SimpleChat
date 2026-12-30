"""Independent service schemas and public ASGI endpoints. Only Kafka and the network are local doubles."""

import asyncio
import os
import re
import secrets
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from starlette.responses import Response

from simplechat import main
from simplechat.bootstrap import (
    call_health,
    call_runtime,
    databases,
    dead_letters,
    presence,
    realtime,
    transport,
)
from simplechat.bootstrap.settings import DATABASES, ROLES, Settings
from simplechat.media.infrastructure.storage import Storage
from simplechat.presence.infrastructure.redis_presence import RedisPresence
from simplechat.presence.infrastructure.signals import RedisSignals
from simplechat.sync.infrastructure.redis_runtime import RedisRuntime
from tests.integration.go_reader import go_reader


def _routes():
    # Order matters for GET vs PUT avatar and the username "avatar".
    lines = iter(
        (Path(__file__).resolve().parents[2] / "Gateway.Caddyfile").read_text().splitlines()
    )
    rules = {}
    for raw in lines:
        line = raw.strip()
        if line.startswith("@"):
            name, kind, *patterns = line.split()
            method = None
            if kind == "{":
                _, method = next(lines).split()
                kind, *patterns = next(lines).split()
                assert next(lines).strip() == "}"
            if kind == "path_regexp":
                _, expression = patterns
                rules[name] = (method, re.compile(expression))
            else:
                assert kind == "path"
                rules[name] = (method, patterns)
        elif line.startswith("handle @"):
            name = line.split()[1]
            yield name[1:], *rules[name]


ROUTES = tuple(_routes())


def route_owner(method, path, *, chat_read="chat"):
    for owner, required, patterns in ROUTES:
        if required and method != required:
            continue
        if isinstance(patterns, re.Pattern):
            if patterns.search(path):
                return chat_read if owner in ("chat-read-get", "chat-read-post") else owner
        elif any(fnmatchcase(path, pattern) for pattern in patterns):
            return owner
    return None


@dataclass
class Cluster:
    settings: Settings
    engines: dict[str, AsyncEngine]
    go_reader_url: str | None = field(default=None, repr=False)

    def config(self, owner):
        binding = DATABASES[owner]
        return replace(
            self.settings,
            service=owner,
            database_url=self.engines[binding].url.render_as_string(hide_password=False)
            if binding
            else "",
            refresh_key=self.settings.refresh_key if owner == "identity" else b"",
            push_key=self.settings.push_key if owner == "notifications" else b"",
        )

    def database(self, owner):
        return async_sessionmaker(self.engines[owner], expire_on_commit=False)


class LocalBroker:
    """Drain committed outbox records deterministically between requests."""

    def __init__(self):
        self.consumers = {}
        self.pending = []
        self.lock = asyncio.Lock()
        self.ready = asyncio.Event()

    async def consume(self, group, topics, handler, *, started=None, batch=None):
        # This fixture delivers single records. Batch semantics use a real inbox separately.
        self.consumers.setdefault(group, (topics, handler))
        if started is not None:
            started.set()
        self.ready.set()
        await asyncio.Event().wait()

    async def send(self, topic, value, *, key, headers):
        self.pending.append(transport.decode_event(topic, key, value))
        done = asyncio.get_running_loop().create_future()
        done.set_result(None)
        return done

    async def drain(self, cluster):
        async with self.lock:
            while True:
                for owner in ("identity", "chat", "media"):
                    await transport.publish_batch(cluster.database(owner), self)
                if not self.pending:
                    return
                events, self.pending = self.pending, []
                for event in events:
                    for topics, handler in self.consumers.values():
                        if event.topic in topics:
                            await handler(event)


class Gateway(FastAPI):
    def __init__(self, apps, broker, cluster):
        super().__init__()
        self.apps = apps
        self.broker = broker
        self.cluster = cluster
        self.chat_read = os.getenv("SIMPLECHAT_CHAT_READ_OWNER", "chat")

    async def __call__(self, scope, receive, send):
        owner = route_owner(scope.get("method", "GET"), scope["path"], chat_read=self.chat_read)
        # Compose exercises the separate File Delivery server.
        if owner == "file-delivery":
            owner = "chat"
        if owner is not None:
            scope["headers"] = [
                (k, v) for k, v in scope["headers"] if k.lower() != b"x-internal-token"
            ]
            await self.apps[owner](scope, receive, send)
            if scope["type"] == "http":
                await self.broker.drain(self.cluster)
            return
        await Response(status_code=404)(scope, receive, send)


@asynccontextmanager
async def _reader_url(engine: AsyncEngine):
    """Use only the reader grants, even when the test server login is a superuser."""
    role = f"reader_{uuid4().hex}"
    password = secrets.token_hex(32)
    async with engine.begin() as conn:
        await conn.exec_driver_sql(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'")
        await conn.exec_driver_sql(f"ALTER ROLE {role} SET simplechat.service TO 'chat-read'")
        await conn.exec_driver_sql(f"ALTER ROLE {role} SET default_transaction_read_only TO on")
        await conn.exec_driver_sql(f'GRANT CONNECT ON DATABASE "{engine.url.database}" TO {role}')
        await conn.exec_driver_sql(f"GRANT USAGE ON SCHEMA public TO {role}")
        await conn.exec_driver_sql(
            f"GRANT SELECT ON {', '.join(databases.CHAT_READ_TABLES)} TO {role}"
        )
    try:
        yield engine.url.set(username=role, password=password).render_as_string(hide_password=False)
    finally:
        async with engine.begin() as conn:
            await conn.exec_driver_sql(f"DROP OWNED BY {role}")
            await conn.exec_driver_sql(f"DROP ROLE {role}")


@asynccontextmanager
async def gateway(cluster: Cluster, monkeypatch: pytest.MonkeyPatch):
    if not cluster.settings.redis_url:
        pytest.skip("Set SIMPLECHAT_TEST_REDIS_URL for service integration tests")
    prefix = f"test:{{{uuid4()}}}:"
    broker = LocalBroker()
    apps = {}
    token = secrets.token_hex(32)

    async def internal(request):
        return await httpx.ASGITransport(app=apps[request.url.host]).handle_async_request(request)

    async def verify(database, owner):
        async with database() as session:
            db, role = (
                await session.execute(
                    text("SELECT current_database(), current_setting('simplechat.service')")
                )
            ).one()
            binding = "chat" if owner == "chat-read" else owner
            assert db == cluster.engines[binding].url.database and role == owner

    async def paused(*args):
        await asyncio.Event().wait()

    async with AsyncExitStack() as stack:
        patch = stack.enter_context(monkeypatch.context())
        patch.setenv("SIMPLECHAT_INTERNAL_TOKEN", token)
        patch.setenv("SIMPLECHAT_CALLS_CHAT_RPC_KEY", secrets.token_hex(32))
        patch.setenv("SIMPLECHAT_CALLS_IDENTITY_RPC_KEY", secrets.token_hex(32))
        patch.setenv("SIMPLECHAT_CHAT_READ_IDENTITY_RPC_KEY", secrets.token_hex(32))
        if cluster.go_reader_url:
            patch.setenv("SIMPLECHAT_CHAT_READ_OWNER", "chat-read")
            patch.setenv("SIMPLECHAT_INBOX_SNAPSHOT_OWNER", "chat-read")
        patch.setenv("SIMPLECHAT_VOIP_RPC_KEY", secrets.token_hex(32))
        patch.setenv("SIMPLECHAT_WEB_CALL_RPC_KEY", secrets.token_hex(32))
        for key in ("TYPING", "PROFILE", "CHAT_PROFILE", "FILES", "INBOX", "HEARTBEAT", "PRESENCE"):
            patch.setenv("SIMPLECHAT_" + key + "_RPC_KEY", secrets.token_hex(32))
        patch.setenv("SIMPLECHAT_DLQ_KEY", secrets.token_hex(32))
        patch.setattr(main, "_verify_database", verify)
        patch.setattr(transport, "consume", broker.consume)
        patch.setattr(realtime, "consume", broker.consume)
        patch.setattr(transport, "publish", paused)
        patch.setattr(
            presence, "RedisSignals", lambda r, channel: RedisSignals(r, prefix + "channel")
        )
        patch.setattr(presence, "RedisPresence", lambda r, d: RedisPresence(r, d, prefix))
        patch.setattr(call_runtime, "CHANNEL", prefix + "channel")
        patch.setattr(realtime, "RedisRuntime", lambda r: RedisRuntime(r, prefix + "channel"))
        client = await stack.enter_async_context(
            httpx.AsyncClient(
                headers={"X-Internal-Token": token},
                transport=httpx.MockTransport(internal),
                trust_env=False,
            )
        )

        # Exercise the actual health contract without external DNS or a shared token.
        @asynccontextmanager
        async def available(monitor):
            if monitor.pilot.enabled:
                async with httpx.AsyncClient(
                    base_url="http://calls:8000", transport=httpx.MockTransport(internal)
                ) as probe:
                    await monitor.refresh(probe)
            yield

        patch.setattr(call_health.Availability, "running", available)
        patch.setattr(transport, "_http", client)
        patch.setattr(transport, "_presence_http", client)

        @asynccontextmanager
        async def pool():
            yield

        patch.setattr(transport, "http_pool", pool)
        redis = await stack.enter_async_context(
            Redis.from_url(cluster.settings.redis_url, decode_responses=True)
        )

        async def cleanup():
            keys = [key async for key in redis.scan_iter(match=prefix + "*")]
            if keys:
                await redis.delete(*keys)

        stack.push_async_callback(cleanup)
        for owner in ROLES:
            if owner == "media" and not Storage.from_env():
                continue
            config = cluster.config(owner)
            if owner == "chat":
                config = replace(config, legacy_files=True)
            if owner == "chat-read":
                if cluster.go_reader_url or "chat-read" not in (
                    os.getenv("SIMPLECHAT_CHAT_READ_OWNER"),
                    os.getenv("SIMPLECHAT_INBOX_SNAPSHOT_OWNER"),
                ):
                    continue
                url = await stack.enter_async_context(_reader_url(cluster.engines["chat"]))
                config = replace(config, database_url=url)
            apps[owner] = main.create_app(config)
        for service in apps.values():
            await stack.enter_async_context(service.router.lifespan_context(service))
        if cluster.go_reader_url:
            apps["chat-read"] = await stack.enter_async_context(
                go_reader(cluster.go_reader_url, cluster.settings.web_origin, apps["identity"])
            )
        async with asyncio.timeout(5):
            expected = {group for group, (owner, _) in dead_letters.OWNERS.items() if owner in apps}
            while broker.consumers.keys() != expected:
                await broker.ready.wait()
                broker.ready.clear()
        await broker.drain(cluster)
        gateway = Gateway(apps, broker, cluster)
        gateway.prefix = prefix
        gateway.redis = redis
        yield gateway

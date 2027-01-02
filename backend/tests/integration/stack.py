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
    call_runtime,
    dead_letters,
    transport,
)
from simplechat.bootstrap.settings import DATABASES, ROLES, Settings
from tests.integration.go_service import (
    SESSION_CLIENTS,
    InboxRPC,
    go_service,
    inbox_service,
    notification_service,
    presence_service,
    profile_service,
    realtime_service,
    session_service,
)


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
                _, *method = next(lines).split()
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
        if required and method not in required:
            continue
        if isinstance(patterns, re.Pattern):
            if patterns.search(path):
                if owner in ("chat-read-get", "chat-read-post"):
                    return chat_read
                if owner in ("chat-actions", "chat-reactions"):
                    return "chat-write"
                return owner
        elif any(fnmatchcase(path, pattern) for pattern in patterns):
            return owner
    return None


@dataclass
class Cluster:
    settings: Settings
    engines: dict[str, AsyncEngine]
    go_reader_url: str | None = field(default=None, repr=False)

    # Only the read-only verification of the second, restored DB lacks a writer.
    go_writer_url: str | None = field(default=None, repr=False)
    go_session_url: str | None = field(default=None, repr=False)

    go_notifications_url: str | None = field(default=None, repr=False)
    go_inbox_url: str | None = field(default=None, repr=False)
    go_profile_url: str | None = field(default=None, repr=False)
    go_presence_url: str | None = field(default=None, repr=False)
    go_media_url: str | None = field(default=None, repr=False)
    registration_env: dict[str, str] = field(default_factory=dict, repr=False)
    push_key: bytes = field(default_factory=lambda: secrets.token_bytes(32), repr=False)

    def config(self, owner):
        binding = DATABASES[owner]
        return replace(
            self.settings,
            service=owner,
            database_url=self.engines[binding].url.render_as_string(hide_password=False)
            if binding
            else "",
            refresh_key=self.settings.refresh_key if owner == "identity" else b"",
        )

    def database(self, owner):
        return async_sessionmaker(self.engines[owner], expire_on_commit=False)


class LocalBroker:
    """Drain committed outbox records deterministically between requests."""

    def __init__(self):
        self.consumers = {}
        self.pending = []
        self.push_commands = []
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
                    # Kafka consumption itself is covered by the Go and Compose suites.
                    if event.topic == "notification.commands.v1":
                        self.push_commands.append(event)
                    for topics, handler in self.consumers.values():
                        if event.topic in topics:
                            await handler(event)


@asynccontextmanager
async def media_consumer(database_url):
    """Pump local Kafka commands into the real Go queue and worker via stdin."""
    process = await asyncio.create_subprocess_exec(
        os.environ["SIMPLECHAT_TEST_MEDIA_GO"],
        "-test.run=^TestLocalBroker$",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        env={
            "PATH": os.environ["PATH"],
            "SIMPLECHAT_TEST_MEDIA_BRIDGE": database_url,
            **{
                key: value
                for key, value in os.environ.items()
                if key.startswith(("SIMPLECHAT_S3_", "SIMPLECHAT_CLAMAV_"))
            },
        },
    )
    assert process.stdin and process.stdout

    async def accept(event):
        async with asyncio.timeout(10):
            wire = str(event.key).encode() + b"\t" + transport._codec.dump_json(event) + b"\n"
            process.stdin.write(wire)
            await process.stdin.drain()
            if await process.stdout.readline() != b"accepted\n":
                raise RuntimeError("Go Media did not commit the command")

    try:
        async with asyncio.timeout(10):
            if await process.stdout.readline() != b"ready\n":
                raise RuntimeError("Go Media test worker failed to start")
        yield accept
    finally:
        process.stdin.close()
        try:
            async with asyncio.timeout(10):
                if await process.wait():
                    raise RuntimeError("Go Media test worker exited with an error")
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()


class Gateway(FastAPI):
    def __init__(self, apps, broker, cluster):
        super().__init__()
        self.apps = apps
        self.broker = broker
        self.cluster = cluster
        self.chat_read = os.environ["SIMPLECHAT_CHAT_READ_OWNER"]

    async def __call__(self, scope, receive, send):
        owner = route_owner(
            scope.get("method", "GET"),
            scope["path"],
            chat_read=self.chat_read,
        )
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
            assert db == cluster.engines[owner].url.database and role == owner

    async def paused(*args):
        await asyncio.Event().wait()

    async with AsyncExitStack() as stack:
        patch = stack.enter_context(monkeypatch.context())
        patch.setenv("SIMPLECHAT_INTERNAL_TOKEN", token)
        patch.setenv("SIMPLECHAT_CALLS_CHAT_RPC_KEY", secrets.token_hex(32))
        patch.setenv("SIMPLECHAT_CALLS_IDENTITY_RPC_KEY", secrets.token_hex(32))
        patch.setenv("SIMPLECHAT_CHAT_READ_IDENTITY_RPC_KEY", secrets.token_hex(32))
        patch.setenv("SIMPLECHAT_CHAT_WRITE_IDENTITY_RPC_KEY", secrets.token_hex(32))
        patch.setenv("SIMPLECHAT_CHAT_WRITE_PROFILE_RPC_KEY", secrets.token_hex(32))
        # Test configuration is independent of the operator's deployment flags.
        use_session = bool(cluster.go_session_url and os.getenv("SIMPLECHAT_TEST_SESSION_GO"))
        combined = use_session or os.getenv("SIMPLECHAT_TEST_INBOX_COMBINED") == "1"
        patch.setenv("SIMPLECHAT_SESSION_OWNER", "session" if use_session else "identity")
        patch.setenv("SIMPLECHAT_INBOX_SESSION_MODE", "combined" if combined else "split")
        patch.setenv("SIMPLECHAT_SESSION_URL", "http://session:8000")
        for caller in (*SESSION_CLIENTS, "REALTIME"):
            patch.setenv(f"SIMPLECHAT_SESSION_{caller}_RPC_KEY", secrets.token_hex(32))
        # All Python applications share the ASGI test process. Direct private
        # contract tests exercise distinct keys and reject cross-service access.
        patch.setenv("SIMPLECHAT_SESSION_RPC_KEY", os.environ["SIMPLECHAT_SESSION_INBOX_RPC_KEY"])
        owner = "chat-read" if cluster.go_reader_url else "chat"
        access = os.getenv("SIMPLECHAT_TEST_CHAT_ACCESS_OWNER", "chat")
        if access == "chat-read" and not cluster.go_reader_url:
            raise RuntimeError("Chat access tests need SIMPLECHAT_TEST_CHAT_READ_GO")
        patch.setenv("SIMPLECHAT_CHAT_ACCESS_OWNER", access)
        for purpose in ("READERS", "TYPING", "PRESENCE"):
            patch.setenv(f"SIMPLECHAT_CHAT_READ_{purpose}_RPC_KEY", secrets.token_hex(32))
        patch.setenv("SIMPLECHAT_CHAT_READ_OWNER", owner)
        patch.setenv("SIMPLECHAT_INBOX_SNAPSHOT_OWNER", owner)
        patch.setenv("SIMPLECHAT_INBOX_IDENTITY_RPC_KEY", secrets.token_hex(32))
        patch.setenv("SIMPLECHAT_PRESENCE_IDENTITY_RPC_KEY", secrets.token_hex(32))
        patch.setenv("SIMPLECHAT_VOIP_RPC_KEY", secrets.token_hex(32))
        patch.setenv("SIMPLECHAT_WEB_CALL_RPC_KEY", secrets.token_hex(32))
        for key in ("TYPING", "PROFILE", "CHAT_PROFILE", "FILES", "INBOX", "HEARTBEAT", "PRESENCE"):
            patch.setenv("SIMPLECHAT_" + key + "_RPC_KEY", secrets.token_hex(32))
        patch.setenv("SIMPLECHAT_DLQ_KEY", secrets.token_hex(32))
        patch.setattr(main, "_verify_database", verify)
        patch.setattr(transport, "consume", broker.consume)
        patch.setattr(transport, "publish", paused)
        patch.setattr(call_runtime, "CHANNEL", prefix + "channel")
        client = await stack.enter_async_context(
            httpx.AsyncClient(
                headers={"X-Internal-Token": token},
                transport=httpx.MockTransport(internal),
                trust_env=False,
            )
        )

        patch.setattr(transport, "_http", client)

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
            config = cluster.config(owner)
            if owner == "chat":
                config = replace(
                    config,
                    legacy_files=True,
                    legacy_list=config.legacy_list or not cluster.go_inbox_url,
                )
            if owner == "identity" and not cluster.go_profile_url:
                # The read-only restore check uses a second DB without service logins.
                config = replace(config, legacy_profiles=True)
            apps[owner] = main.create_app(config)
        for service in apps.values():
            await stack.enter_async_context(service.router.lifespan_context(service))
        session_url = None
        if cluster.go_session_url:
            apps["session"], wss_session_url = await stack.enter_async_context(
                session_service(cluster.go_session_url)
            )
            if use_session:
                session_url = wss_session_url
        if cluster.go_reader_url:
            apps["chat-read"] = await stack.enter_async_context(
                go_service(
                    cluster.go_reader_url,
                    cluster.settings.web_origin,
                    apps["identity"],
                    session_url=session_url,
                )
            )
        if cluster.go_presence_url:
            apps["presence"] = await stack.enter_async_context(
                presence_service(cluster, apps, prefix, session_url)
            )
        if cluster.go_writer_url:
            apps["chat-write"] = await stack.enter_async_context(
                go_service(
                    cluster.go_writer_url,
                    cluster.settings.web_origin,
                    apps["identity"],
                    writer=True,
                    session_url=session_url,
                )
            )
        inbox_rpc = InboxRPC(apps)
        if cluster.go_inbox_url:
            apps["inbox"] = await stack.enter_async_context(inbox_service(cluster, inbox_rpc))
        else:
            apps["inbox"] = apps["chat"]
        if cluster.go_notifications_url:
            apps["notifications"] = await stack.enter_async_context(
                notification_service(cluster, apps, session_url)
            )
        if cluster.go_profile_url:
            apps["profile"] = await stack.enter_async_context(
                profile_service(cluster, apps["identity"], session_url)
            )
        else:
            apps["profile"] = apps["identity"]
        async with asyncio.timeout(5):
            expected = {
                group
                for group, (owner, _) in dead_letters.OWNERS.items()
                if owner in ROLES and owner in apps
            }
            while broker.consumers.keys() != expected:
                await broker.ready.wait()
                broker.ready.clear()
        if cluster.go_media_url and (
            os.getenv("SIMPLECHAT_TEST_S3") or os.getenv("SIMPLECHAT_TEST_RESTORE") == "1"
        ):
            handler = await stack.enter_async_context(media_consumer(cluster.go_media_url))
            broker.consumers["media"] = ({"media.commands.v1"}, handler)
        gateway = Gateway(apps, broker, cluster)
        if cluster.go_session_url:

            def worker():
                return realtime_service(cluster, apps, prefix, wss_session_url)

            gateway.second_realtime = worker
            apps["realtime"] = await stack.enter_async_context(worker())

            # Stand in for Kafka's consumer only. The real Go replicas independently
            # subscribe to Redis, authorize recipients and deliver WebSocket frames.
            async def publish(event):
                if event.kind == "chat.changed":
                    await redis.publish(prefix + "channel", f"{event.key}:{event.payload['seq']}")
                elif event.kind in {"user.changed", "session.revoked"} or (
                    event.kind == "profile.changed" and event.payload["profile_version"] > 1
                ):
                    await redis.publish(prefix + "channel", f"user:{event.key}")

            broker.consumers["realtime.v1"] = ({"chat.events.v1", "identity.events.v1"}, publish)
        await broker.drain(cluster)
        gateway.prefix = prefix
        gateway.redis = redis
        gateway.inbox_rpc = inbox_rpc
        gateway.session_url = session_url
        yield gateway

"""Loopback HTTP bridges for the local Go binaries."""

import asyncio
import os
import socket
from contextlib import asynccontextmanager

import httpx
import uvicorn
from starlette.requests import Request
from starlette.responses import Response


@asynccontextmanager
async def _identity_url(identity, service, session_url):
    # Expose only the RPCs each binary needs. Identity verifies the real per-service keys.
    paths = set()
    if not session_url:
        paths.add("/internal/resolve")
    if service == "chat-write":
        paths.add("/internal/profiles/snapshot")
    elif service == "profile":
        paths.update({"/internal/profiles/lookup", "/internal/profiles/export"})

    async def resolve(scope, receive, send):
        if scope["path"] in paths:
            await identity(scope, receive, send)
        else:
            await Response(status_code=404)(scope, receive, send)

    async with _rpc_url(resolve) as url:
        yield url


@asynccontextmanager
async def _rpc_url(resolve):
    server = uvicorn.Server(
        uvicorn.Config(
            resolve,
            lifespan="off",
            access_log=False,
            log_config=None,
            proxy_headers=False,
            ws="none",
        )
    )
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("RPC test bridge stopped during startup")
                    await asyncio.sleep(0.01)
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            server.should_exit = True
            await task


SESSION_CLIENTS = (
    "CHAT",
    "CHAT_READ",
    "CHAT_WRITE",
    "PROFILE",
    "PRESENCE",
    "NOTIFICATIONS",
    "CALLS",
    "FILE_DELIVERY",
    "INBOX",
)


@asynccontextmanager
async def session_service(database_url):
    credentials = {
        f"SIMPLECHAT_SESSION_{client}_RPC_KEY": os.environ[f"SIMPLECHAT_SESSION_{client}_RPC_KEY"]
        for client in (*SESSION_CLIENTS, "REALTIME")
    }
    async with _binary("session", database_url, credentials) as result:
        yield result


def access_config(*purposes):
    keys = ["SIMPLECHAT_CHAT_ACCESS_OWNER"]
    keys.extend(f"SIMPLECHAT_CHAT_READ_{purpose}_RPC_KEY" for purpose in purposes)
    return {key: os.environ[key] for key in keys}


@asynccontextmanager
async def go_service(database_url, web_origin, identity, *, writer=False, session_url=None):
    service = "chat-write" if writer else "chat-read"
    prefix = service.replace("-", "_").upper()
    keys = [
        prefix + "_IDENTITY_RPC_KEY",
        "CHAT_WRITE_PROFILE_RPC_KEY" if writer else "INBOX_RPC_KEY",
    ]
    async with _identity_url(identity, service, session_url) as identity_url:
        config = {
            "SIMPLECHAT_IDENTITY_URL": identity_url,
            "SIMPLECHAT_WEB_ORIGIN": web_origin,
            "SIMPLECHAT_FORWARDING": os.getenv("SIMPLECHAT_FORWARDING", "0"),
            **{"SIMPLECHAT_" + key: os.environ["SIMPLECHAT_" + key] for key in keys},
        }
        if session_url:
            config.update(
                SIMPLECHAT_SESSION_OWNER="session",
                SIMPLECHAT_SESSION_URL=session_url,
                SIMPLECHAT_SESSION_RPC_KEY=os.environ[f"SIMPLECHAT_SESSION_{prefix}_RPC_KEY"],
            )
        if not writer:
            config.update(access_config("READERS", "TYPING", "PRESENCE"))
        async with _binary(service, database_url, config) as (proxy, origin):
            proxy.origin = origin
            yield proxy


@asynccontextmanager
async def _binary(service, database_url, config):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        listen = f"127.0.0.1:{sock.getsockname()[1]}"
    prefix = service.replace("-", "_").upper()
    async with httpx.AsyncClient(base_url=f"http://{listen}", trust_env=False) as client:
        process = await asyncio.create_subprocess_exec(
            os.environ[
                "SIMPLECHAT_TEST_WSS_SESSION_GO"
                if service == "session"
                else f"SIMPLECHAT_TEST_{prefix}_GO"
            ],
            env={
                "SIMPLECHAT_SERVICE": service,
                "SIMPLECHAT_DATABASE_URL": database_url,
                f"SIMPLECHAT_{prefix}_LISTEN": listen,
                **config,
            },
        )
        try:
            async with asyncio.timeout(10):
                while True:
                    if process.returncode is not None:
                        raise RuntimeError(
                            f"{service} exited during startup ({process.returncode})"
                        )
                    try:
                        health = await client.get("/health")
                    except httpx.ConnectError:
                        await asyncio.sleep(0.025)
                        continue
                    if service == "realtime" and health.status_code == 503:
                        # The listener can be ready just before the Redis subscription.
                        await asyncio.sleep(0.025)
                        continue
                    assert health.raise_for_status().json() == {"service": service}
                    break

            async def proxy(scope, receive, send):
                request = Request(scope, receive)
                path = scope["raw_path"]
                if query := scope["query_string"]:
                    path += b"?" + query
                result = await client.request(
                    request.method,
                    client.base_url.copy_with(raw_path=path),
                    headers=scope["headers"],
                    content=await request.body(),
                )
                response = Response(result.content, status_code=result.status_code)
                response.raw_headers.extend(
                    (key, value)
                    for key, value in result.headers.raw
                    if key.lower()
                    not in {b"content-length", b"content-encoding", b"transfer-encoding"}
                )
                await response(scope, receive, send)

            yield proxy, f"http://{listen}"
        finally:
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), 5)
                except TimeoutError:
                    process.kill()
                    await process.wait()


class InboxRPC:
    """Expose the loopback dependencies of Inbox, including its real scoped credentials."""

    def __init__(self, apps):
        self.apps = apps
        self.resolver = os.environ["SIMPLECHAT_SESSION_OWNER"]
        self.reader = os.environ["SIMPLECHAT_INBOX_SNAPSHOT_OWNER"]
        self.combined = os.environ["SIMPLECHAT_INBOX_SESSION_MODE"] == "combined"

    async def post(self, service, path, request):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.apps[service], raise_app_exceptions=False),
            base_url=f"http://{service}:8000",
        ) as client:
            return await client.post(
                path, headers=request.headers.raw, content=await request.body()
            )

    async def __call__(self, scope, receive, send):
        path = scope["path"]
        if path in {"/internal/inbox/snapshot", "/internal/inbox/snapshot-v2"}:
            owner = self.reader
        elif path == "/internal/resolve-inbox" and self.combined:
            owner = self.resolver
        elif path in {"/internal/resolve", "/internal/security-preview"} and not self.combined:
            owner = self.resolver
        else:
            await Response(status_code=404)(scope, receive, send)
            return
        result = await self.post(owner, path, Request(scope, receive))
        await Response(result.content, result.status_code, media_type="application/json")(
            scope, receive, send
        )


@asynccontextmanager
async def inbox_service(cluster, rpc):
    async with _rpc_url(rpc) as url:
        config = {
            "SIMPLECHAT_WEB_ORIGIN": cluster.settings.web_origin,
            f"SIMPLECHAT_{rpc.resolver.upper()}_URL": url,
            f"SIMPLECHAT_{rpc.reader.upper().replace('-', '_')}_URL": url,
            "SIMPLECHAT_SESSION_OWNER": rpc.resolver,
            "SIMPLECHAT_INBOX_SNAPSHOT_OWNER": rpc.reader,
            "SIMPLECHAT_INBOX_SESSION_MODE": os.environ["SIMPLECHAT_INBOX_SESSION_MODE"],
            "SIMPLECHAT_SESSION_RPC_KEY": os.environ["SIMPLECHAT_SESSION_INBOX_RPC_KEY"],
            "SIMPLECHAT_INBOX_RPC_KEY": os.environ["SIMPLECHAT_INBOX_RPC_KEY"],
            "SIMPLECHAT_INBOX_IDENTITY_RPC_KEY": os.environ["SIMPLECHAT_INBOX_IDENTITY_RPC_KEY"],
            "SIMPLECHAT_INBOX_SNAPSHOT": os.getenv("SIMPLECHAT_INBOX_SNAPSHOT", "v1"),
            **{
                "SIMPLECHAT_" + key: os.getenv("SIMPLECHAT_" + key, "0")
                for key in (
                    "SAVED_MESSAGES",
                    "FORWARDING",
                    "VOICE_MESSAGES",
                    "VOICE_TRANSCRIPTION",
                    "LOCAL_TRANSCRIPTION",
                )
            },
        }
        async with _binary("inbox", cluster.go_inbox_url, config) as (proxy, _):
            yield proxy


@asynccontextmanager
async def profile_service(cluster, identity, session_url):
    # Keep Kafka offline to exercise the authoritative reads during projection lag.
    with socket.socket() as kafka:
        kafka.bind(("127.0.0.1", 0))
        async with _identity_url(identity, "profile", session_url) as url:
            config = {
                "SIMPLECHAT_KAFKA_BOOTSTRAP_SERVERS": f"127.0.0.1:{kafka.getsockname()[1]}",
                "SIMPLECHAT_WEB_ORIGIN": cluster.settings.web_origin,
                "SIMPLECHAT_IDENTITY_URL": url,
                "SIMPLECHAT_PROFILE_RPC_KEY": os.environ["SIMPLECHAT_PROFILE_RPC_KEY"],
                "SIMPLECHAT_DLQ_KEY": os.environ["SIMPLECHAT_DLQ_KEY"],
            }
            for key in ("SIMPLECHAT_LOOKUP_PER_MINUTE", "SIMPLECHAT_ACCOUNT_LOOKUP_PER_MINUTE"):
                if key in os.environ:
                    config[key] = os.environ[key]
            if session_url:
                config.update(
                    SIMPLECHAT_SESSION_OWNER="session",
                    SIMPLECHAT_SESSION_URL=session_url,
                    SIMPLECHAT_SESSION_RPC_KEY=os.environ["SIMPLECHAT_SESSION_PROFILE_RPC_KEY"],
                )
            async with _binary("profile", cluster.go_profile_url, config) as (proxy, _):
                yield proxy


@asynccontextmanager
async def presence_service(cluster, apps, prefix, session_url):
    async def resolve(scope, receive, send):
        if scope["path"] == "/internal/realtime/peers":
            await apps["chat"](scope, receive, send)
        elif not session_url and scope["path"] == "/internal/resolve":
            await apps["identity"](scope, receive, send)
        else:
            await Response(status_code=404)(scope, receive, send)

    async with _rpc_url(resolve) as url:
        config = {
            **access_config("PRESENCE"),
            "SIMPLECHAT_WEB_ORIGIN": cluster.settings.web_origin,
            "SIMPLECHAT_IDENTITY_URL": url,
            "SIMPLECHAT_CHAT_URL": url,
            "SIMPLECHAT_REDIS_URL": cluster.settings.redis_url,
            "SIMPLECHAT_TEST_PRESENCE_PREFIX": prefix,
            **{
                "SIMPLECHAT_" + key: os.environ["SIMPLECHAT_" + key]
                for key in ("PRESENCE_IDENTITY_RPC_KEY", "PRESENCE_RPC_KEY", "HEARTBEAT_RPC_KEY")
            },
        }
        if "chat-read" in apps:
            config["SIMPLECHAT_CHAT_READ_URL"] = apps["chat-read"].origin
        if session_url:
            config.update(
                SIMPLECHAT_SESSION_OWNER="session",
                SIMPLECHAT_SESSION_URL=session_url,
                SIMPLECHAT_SESSION_RPC_KEY=os.environ["SIMPLECHAT_SESSION_PRESENCE_RPC_KEY"],
            )
        async with _binary("presence", cluster.go_presence_url, config) as (proxy, _):
            yield proxy


@asynccontextmanager
async def notification_service(cluster, apps, session_url):
    """Expose just the private routes Notifications uses, with real RPC credentials."""

    async def resolve(scope, receive, send):
        path = scope["path"]
        if path in {"/internal/push/message", "/internal/push/membership"}:
            owner = "chat"
        elif path in {
            "/internal/push/security",
            "/internal/push/session",
            "/internal/push/inactive",
        } or (not session_url and path == "/internal/resolve"):
            owner = "identity"
        elif path in {
            "/internal/calls/group-verify",
            "/internal/calls/activity-verify",
            "/internal/calls/web-push-claim",
        }:
            owner = "calls"
        else:
            await Response(status_code=404)(scope, receive, send)
            return
        await apps[owner](scope, receive, send)

    # Bind without listening. The Kafka client cannot connect to another broker.
    with socket.socket() as kafka:
        kafka.bind(("127.0.0.1", 0))
        async with _rpc_url(resolve) as url:
            config = {
                "SIMPLECHAT_KAFKA_BOOTSTRAP_SERVERS": f"127.0.0.1:{kafka.getsockname()[1]}",
                "SIMPLECHAT_WEB_ORIGIN": cluster.settings.web_origin,
                "SIMPLECHAT_IDENTITY_URL": url,
                "SIMPLECHAT_CHAT_URL": url,
                "SIMPLECHAT_CALLS_URL": url,
                "SIMPLECHAT_PUSH_KEY": cluster.push_key.hex(),
                **cluster.registration_env,
                **{
                    "SIMPLECHAT_" + key: os.environ["SIMPLECHAT_" + key]
                    for key in ("INTERNAL_TOKEN", "VOIP_RPC_KEY", "WEB_CALL_RPC_KEY", "DLQ_KEY")
                },
            }
            if session_url:
                config.update(
                    SIMPLECHAT_SESSION_OWNER="session",
                    SIMPLECHAT_SESSION_URL=session_url,
                    SIMPLECHAT_SESSION_RPC_KEY=os.environ[
                        "SIMPLECHAT_SESSION_NOTIFICATIONS_RPC_KEY"
                    ],
                )
            async with _binary("notifications", cluster.go_notifications_url, config) as (proxy, _):
                yield proxy


@asynccontextmanager
async def realtime_service(cluster, apps, prefix, session_url):
    from tests.socket_client import realtime_proxy

    routes = {
        "/health": "calls",
        "/internal/realtime/consume": "identity",
        "/internal/realtime/readers": "chat",
        "/internal/realtime/typing-peer": "chat",
        "/internal/presence/connect": "presence",
        "/internal/presence/renew": "presence",
        "/internal/presence/disconnect": "presence",
    }

    async def resolve(scope, receive, send):
        if owner := routes.get(scope["path"]):
            await apps[owner](scope, receive, send)
        else:
            await Response(status_code=404)(scope, receive, send)

    with socket.socket() as kafka:
        kafka.bind(("127.0.0.1", 0))
        async with _rpc_url(resolve) as url:
            config = {
                **access_config("READERS", "TYPING"),
                "SIMPLECHAT_KAFKA_BOOTSTRAP_SERVERS": f"127.0.0.1:{kafka.getsockname()[1]}",
                "SIMPLECHAT_WEB_ORIGIN": cluster.settings.web_origin,
                "SIMPLECHAT_IDENTITY_URL": url,
                "SIMPLECHAT_CHAT_URL": url,
                "SIMPLECHAT_PRESENCE_URL": url,
                "SIMPLECHAT_CALLS_URL": url,
                "SIMPLECHAT_SESSION_URL": session_url,
                "SIMPLECHAT_REDIS_URL": cluster.settings.redis_url,
                "SIMPLECHAT_TEST_PRESENCE_PREFIX": prefix,
                "SIMPLECHAT_REALTIME_STATS": "1",
                **{
                    "SIMPLECHAT_" + key: os.environ["SIMPLECHAT_" + key]
                    for key in (
                        "DLQ_KEY",
                        "INTERNAL_TOKEN",
                        "HEARTBEAT_RPC_KEY",
                        "TYPING_RPC_KEY",
                        "SESSION_REALTIME_RPC_KEY",
                        "TYPING",
                        "CALLS",
                        "CALLS_ACCOUNTS",
                        "VIDEO_CALLS",
                        "VIDEO_CALLS_ACCOUNTS",
                        "GROUP_CALLS",
                    )
                    if "SIMPLECHAT_" + key in os.environ
                },
            }
            if "chat-read" in apps:
                config["SIMPLECHAT_CHAT_READ_URL"] = apps["chat-read"].origin
            async with _binary("realtime", "", config) as (proxy, origin):
                yield realtime_proxy(proxy, origin, config["SIMPLECHAT_INTERNAL_TOKEN"])


class PresenceRPC:
    """Seed and verify leases directly on Go Presence, outside a live socket."""

    def __init__(self, app):
        self.target = app.apps["presence"]

    async def request(self, operation, **payload):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.target),
            base_url="http://presence",
            headers={"X-Internal-Token": os.environ["SIMPLECHAT_HEARTBEAT_RPC_KEY"]},
        ) as client:
            response = await client.post("/internal/presence/" + operation, json=payload)
            response.raise_for_status()
            return response.json() if response.content else None

    async def connect(self, account, connection):
        from datetime import UTC, datetime

        return await self.request(
            "connect",
            account_id=str(account),
            connection_id=str(connection),
            confirmed_at=datetime.now(UTC).isoformat(),
        )

    async def renew(self, connections):
        from uuid import UUID

        result = await self.request("renew", ids=[str(identifier) for identifier in connections])
        return {UUID(identifier) for identifier in result}

    async def disconnect(self, connection, *, lost):
        await self.request("disconnect", connection_id=str(connection), lost=lost)

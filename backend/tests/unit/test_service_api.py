import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest

from simplechat import main, openapi
from simplechat.bootstrap import inbox, transport
from simplechat.bootstrap.directory import RemoteSessions
from simplechat.bootstrap.settings import ROLES, Settings
from simplechat.main import create_app, create_service
from simplechat.shared.errors import AppError
from tests.integration.stack import route_owner

CONFIG = Settings(
    "postgresql+asyncpg://localhost/schema", bytes(32), "identity", redis_url="redis://localhost"
)


def _operations(spec):
    # FastAPI qualifies identically named schemas (e.g. Purpose) only in the
    # aggregate document. Compare the actual fields, including nested models.
    def expand(node):
        if isinstance(node, list):
            return [expand(v) for v in node]
        if isinstance(node, dict):
            if "$ref" in node:
                schema = spec["components"]["schemas"][node["$ref"].split("/")[-1]]
                return expand(schema | {k: v for k, v in node.items() if k != "$ref"})
            return {k: expand(v) for k, v in node.items()}
        return node

    return expand(spec["paths"])


def test_each_operation_has_exactly_one_default_owner() -> None:
    contract = openapi.contract()
    combined = {}
    for role in ROLES:
        spec = create_app(replace(CONFIG, service=role)).openapi()
        for path, methods in _operations(spec).items():
            for method, operation in methods.items():
                assert method not in combined.setdefault(path, {}), (method, path)
                combined[path][method] = operation
                assert route_owner(method.upper(), path) == role, (method, path)
    # Only Go serves these GETs in normal operation. The rollback handlers must
    # expose the same contract without changing the owner of the avatar writes.
    fallback = create_app(replace(CONFIG, service="chat", legacy_files=True, legacy_list=True))
    chat_contract = _operations(fallback.openapi())
    for path in (
        "/v1/messages/{message_id}/attachment",
        "/v1/chats/{chat_id}/avatar",
        "/v1/profiles/{account_id}/avatar",
    ):
        assert route_owner("GET", path) == "file-delivery"
        assert "get" not in combined.setdefault(path, {})
        combined[path]["get"] = chat_contract[path]["get"]
    assert "media" not in ROLES
    assert route_owner("POST", "/v1/uploads") == "chat"
    assert "inbox" not in ROLES
    assert route_owner("GET", "/v1/chats") == "inbox"
    assert "get" not in combined.setdefault("/v1/chats", {})
    combined["/v1/chats"]["get"] = chat_contract["/v1/chats"]["get"]
    assert "profile" not in ROLES
    identity = create_app(replace(CONFIG, service="identity", legacy_profiles=True))
    profile_contract = _operations(identity.openapi())
    for path in ("/v1/me", "/v1/profiles/by-username/{username}"):
        assert route_owner("GET", path) == "profile"
        assert "get" not in combined.setdefault(path, {})
        combined[path]["get"] = profile_contract[path]["get"]
    # These Go-only APIs have schema declarations in the Python exporter.
    for path, methods in _operations(contract).items():
        for method, operation in methods.items():
            if route_owner(method.upper(), path) in {"chat-write", "notifications", "presence"}:
                assert method not in combined.setdefault(path, {})
                combined[path][method] = operation
    assert combined == _operations(contract)
    assert "presence" not in ROLES
    assert set(combined["/v1/presence"]) == {"get"}
    assert route_owner("GET", "/v1/presence") == "presence"
    assert route_owner("POST", "/internal/presence/renew") is None
    assert set(combined["/v1/notifications/web"]) == {"get", "put", "delete"}
    assert set(combined["/v1/calls/{call_id}/presented"]) == {"post"}
    assert route_owner("POST", "/internal/web-push/ring") is None
    assert route_owner("POST", "/internal/calls/web-push-claim") is None
    assert "realtime" not in ROLES
    assert route_owner("GET", "/v1/events") == "realtime"
    assert route_owner("GET", "/v1/calls/signal") == "calls"
    assert route_owner("POST", "/v1/calls") == "calls"
    assert route_owner("GET", "/v1/calls-other") is None
    assert route_owner("GET", "/.well-known/apple-app-site-association") == "identity"
    assert route_owner("GET", "/v1/profiles/by-username/avatar") == "profile"
    assert route_owner("GET", "/v1/profiles/abc/avatar") == "file-delivery"
    assert route_owner("GET", "/v1/profiles/abc") == "identity"
    assert route_owner("GET", "/v1/chats/abc/avatar") == "file-delivery"
    assert route_owner("PUT", "/v1/chats/abc/avatar") == "chat"
    assert route_owner("POST", "/internal/files/resolve") is None


def test_only_go_owns_notification_routes():
    assert "notifications" not in ROLES
    routes = {
        path: set(methods)
        for path, methods in openapi.contract()["paths"].items()
        if path.startswith("/v1/notifications/")
    }
    assert routes == {
        "/v1/notifications/device": {"put", "delete"},
        "/v1/notifications/voip-device": {"put", "delete"},
        "/v1/notifications/web": {"get", "put", "delete"},
        "/v1/notifications/call-activities/{binding_id}": {"put", "delete"},
    }
    for path, methods in routes.items():
        for method in methods:
            assert route_owner(method.upper(), path) == "notifications"


def test_gateway_can_move_only_four_queries_from_chat_to_go() -> None:
    prefix = "/v1/chats/{chat_id}"
    expected = {
        prefix + "/messages": "get",
        prefix + "/messages/{message_id}/context": "get",
        prefix + "/events": "get",
        prefix + "/forward-origins": "post",
    }
    queries = {
        (path, method)
        for path, methods in openapi.contract()["paths"].items()
        for method in methods
        if route_owner(method.upper(), path, chat_read="chat-read") == "chat-read"
    }
    assert queries == set(expected.items())
    for path, method in queries:
        assert route_owner(method.upper(), path) == "chat"


def test_only_go_owns_all_five_message_commands():
    expected = {
        ("POST", "/v1/chats/{chat_id}/messages"),
        ("PATCH", "/v1/messages/{message_id}"),
        ("DELETE", "/v1/messages/{message_id}"),
        ("PUT", "/v1/messages/{message_id}/reactions/{emoji_id}"),
        ("DELETE", "/v1/messages/{message_id}/reactions/{emoji_id}"),
    }
    for reader in ("chat", "chat-read"):
        found = {
            (verb.upper(), path)
            for path, methods in openapi.contract()["paths"].items()
            for verb in methods
            if route_owner(verb.upper(), path, chat_read=reader) == "chat-write"
        }
        assert found == expected
    assert route_owner("GET", "/internal/admission") is None
    assert route_owner("GET", "/internal/diagnostics") is None


async def test_chat_rejects_reader_login_or_wrong_database_binding() -> None:
    database = MagicMock()
    session = database.return_value.__aenter__.return_value
    binding = MagicMock()
    session.execute = AsyncMock(return_value=binding)
    for login, db, service in (
        ("sc_chat_read", "chat_db", "chat-read"),
        ("sc_chat_read", "chat_db", "chat"),
        ("sc_chat_write", "chat_db", "chat"),
        ("sc_chat", "chat_db", "chat-read"),
        ("sc_chat", "identity_db", "chat"),
    ):
        binding.one.return_value = (login, db, service)
        with pytest.raises(RuntimeError, match="Database login"):
            await main._verify_database(database, "chat")
    binding.one.return_value = ("sc_chat", "chat_db", "chat")
    await main._verify_database(database, "chat")


async def test_chat_history_never_retries_activity_on_identity_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve = AsyncMock(return_value=httpx.Response(503))
    api = create_app(replace(CONFIG, service="chat"))
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(resolve)) as rpc,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as client,
    ):
        monkeypatch.setattr(transport, "_http", rpc)
        response = await client.get(
            f"/v1/chats/{uuid4()}/messages",
            headers={
                "X-SimpleChat-Client": "ios",
                "X-Session-Id": str(uuid4()),
                "Authorization": "Bearer test",
                "X-User-Activity": "1",
            },
        )
    assert response.status_code == 503
    resolve.assert_awaited_once()
    assert resolve.await_args.args[0].url.path == "/internal/resolve"


async def test_only_snapshot_rpcs_can_target_chat_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIMPLECHAT_INBOX_RPC_KEY", "i" * 64)
    monkeypatch.setenv("SIMPLECHAT_CHAT_READ_URL", "http://reader:8000")
    post = AsyncMock(return_value=httpx.Response(204))
    client = AsyncMock(post=post)
    monkeypatch.setattr(transport, "_http", client)
    for path in (inbox.PATH, inbox.PATH_V2):
        await transport.post("chat-read", path, {})
        assert post.await_args.args[0] == "http://reader:8000" + path
        assert post.await_args.kwargs["headers"]["X-Internal-Token"] == "i" * 64
    for path in ("/internal/files/resolve", "/internal/resolve", "/internal/realtime/peers"):
        with pytest.raises(ValueError, match="Invalid internal destination"):
            await transport.post("chat-read", path, {})
    assert post.await_count == 2


async def test_profile_and_invitation_links_share_the_passkey_domain() -> None:
    app_id = "ABCDEFGHIJ.chat.simple"
    app = create_app(replace(CONFIG, apple_app_id=app_id))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/.well-known/apple-app-site-association")
        assert response.raise_for_status().json() == {
            "webcredentials": {"apps": [app_id]},
            "applinks": {"details": [{"appID": app_id, "paths": ["/@*", "/invite/*", "/call/*"]}]},
        }


@pytest.mark.parametrize(
    ("role", "path"), [("identity", "/internal/profiles"), ("chat", "/internal/realtime/readers")]
)
async def test_private_endpoints_require_internal_credentials(
    role: str, path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIMPLECHAT_INTERNAL_TOKEN", "s" * 64)
    api = create_app(replace(CONFIG, service=role))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api), base_url="http://test"
    ) as client:
        for headers in ([], [("X-Internal-Token", "wrong")], [("X-Internal-Token", "s" * 64)] * 2):
            assert (await client.post(path, json={}, headers=headers)).status_code == 403


async def test_chat_read_rejects_duplicate_credentials_and_cannot_handle_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve = AsyncMock(side_effect=AppError("service_unavailable", 503))
    monkeypatch.setattr(RemoteSessions, "resolve", resolve)
    api = create_app(replace(CONFIG, service="chat"))
    path = f"/v1/chats/{uuid4()}/messages"
    body = {"kind": "text", "client_message_id": str(uuid4()), "text": "test"}
    headers = [
        ("X-Membership-Id", str(uuid4())),
        ("X-SimpleChat-Client", "ios"),
        ("X-Session-Id", str(uuid4())),
        ("Authorization", "Bearer test"),
    ]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api), base_url="http://test"
    ) as client:
        assert (await client.post(path, headers=headers, json=body)).status_code == 405
        for duplicate in headers[-2:]:
            response = await client.get(path, headers=[*headers, duplicate])
            assert response.status_code == 401
            assert response.json() == {"code": "invalid_session"}
        resolve.assert_not_awaited()
        response = await client.get(path, headers=headers)
        resolve.assert_awaited_once()
        assert response.status_code == 503
        assert response.json() == {"code": "service_unavailable"}
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["X-Content-Type-Options"] == "nosniff"


@pytest.mark.parametrize(
    "role",
    [
        "all",
        "api",
        "",
        "unknown",
        "file-delivery",
        "chat-read",
        "chat-write",
        "profile",
        "inbox",
        "presence",
        "realtime",
    ],
)
def test_invalid_role_never_exposes_a_combined_api(
    role: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIMPLECHAT_SERVICE", role)
    with pytest.raises(ValueError, match="Invalid SIMPLECHAT_SERVICE"):
        create_service()


def test_entry_point_requires_an_explicit_role(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SIMPLECHAT_SERVICE", raising=False)
    with pytest.raises(KeyError, match="SIMPLECHAT_SERVICE"):
        create_service()


def test_chat_exposes_the_list_only_for_explicit_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIMPLECHAT_DATABASE_URL", CONFIG.database_url)
    monkeypatch.setenv("SIMPLECHAT_INBOX_SNAPSHOT", "v2-preview")
    monkeypatch.setenv("SIMPLECHAT_INBOX_SNAPSHOT_OWNER", "chat-read")
    for owner in ("inbox", "chat"):
        monkeypatch.setenv("SIMPLECHAT_INBOX_OWNER", owner)
        app = create_app(Settings.from_env("chat"))
        assert ("get" in app.openapi()["paths"].get("/v1/chats", {})) == (owner == "chat")


def test_only_identity_requires_the_refresh_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIMPLECHAT_DATABASE_URL", CONFIG.database_url)
    monkeypatch.setenv("SIMPLECHAT_REDIS_URL", CONFIG.redis_url)
    monkeypatch.delenv("SIMPLECHAT_PUSH_KEY", raising=False)
    monkeypatch.delenv("SIMPLECHAT_REFRESH_KEY", raising=False)
    with pytest.raises(ValueError, match="SIMPLECHAT_REFRESH_KEY"):
        Settings.from_env("identity")
    monkeypatch.setenv("SIMPLECHAT_REFRESH_KEY", "03" * 32)
    for role in ROLES:
        config = Settings.from_env(role)
        assert bool(config.refresh_key) == (role == "identity")
        assert bool(config.redis_url) == (role == "calls")
        assert bool(config.database_url) == (role != "calls")


@pytest.mark.parametrize(
    "key",
    [
        "FILES_IDENTITY_RPC_KEY",
        "CHAT_READ_IDENTITY_RPC_KEY",
        "CHAT_WRITE_IDENTITY_RPC_KEY",
        "PRESENCE_IDENTITY_RPC_KEY",
    ],
)
async def test_identity_key_only_authorizes_session_resolution(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    monkeypatch.setenv("SIMPLECHAT_INTERNAL_TOKEN", "a" * 64)
    monkeypatch.setenv("SIMPLECHAT_" + key, "b" * 64)
    monkeypatch.setenv("SIMPLECHAT_FILES_RPC_KEY", "c" * 64)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(CONFIG)), base_url="http://test"
    ) as client:
        # Invalid payloads reach request validation only for an authorized caller.
        for path, token, status in (
            ("/internal/resolve", "b", 422),
            ("/internal/profiles", "b", 403),
            ("/internal/profiles/snapshot", "b", 403),
            ("/internal/security-preview", "b", 403),
            ("/internal/push/session", "b", 403),
            ("/internal/resolve", "c", 403),
        ):
            response = await client.post(path, json={}, headers={"X-Internal-Token": token * 64})
            assert response.status_code == status


async def test_calls_can_only_resolve_and_check_sessions_on_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SIMPLECHAT_INTERNAL_TOKEN", "a" * 64)
    monkeypatch.setenv("SIMPLECHAT_CALLS_IDENTITY_RPC_KEY", "b" * 64)
    monkeypatch.setenv("SIMPLECHAT_FILES_IDENTITY_RPC_KEY", "c" * 64)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(CONFIG)), base_url="http://test"
    ) as client:
        for path, token, status in (
            ("/internal/calls/live", "b", 200),  # Empty binding set is not live.
            ("/internal/calls/live", "a", 403),
            ("/internal/calls/group-live", "b", 200),
            ("/internal/calls/group-live", "a", 403),
            ("/internal/resolve", "b", 422),
            ("/internal/push/session", "b", 422),
            ("/internal/push/session", "a", 422),  # Notifications still has access.
            ("/internal/push/session", "c", 403),
            ("/internal/security-preview", "b", 403),
            ("/internal/profiles", "b", 403),
        ):
            response = await client.post(path, json={}, headers={"X-Internal-Token": token * 64})
            assert response.status_code == status, (path, token)


@pytest.mark.parametrize(
    ("role", "path", "key"),
    [
        ("calls", "/internal/calls/web-push-claim", "WEB_CALL_RPC_KEY"),
        ("chat", "/internal/calls/peers", "CALLS_CHAT_RPC_KEY"),
        ("chat", "/internal/calls/group-rights", "CALLS_CHAT_RPC_KEY"),
        ("calls", "/internal/calls/group-verify", "WEB_CALL_RPC_KEY"),
        ("chat", "/internal/files/resolve", "FILES_RPC_KEY"),
        ("chat", "/internal/inbox/snapshot", "INBOX_RPC_KEY"),
        ("chat", "/internal/inbox/snapshot-v2", "INBOX_RPC_KEY"),
        ("identity", "/internal/profiles/lookup", "PROFILE_RPC_KEY"),
        ("identity", "/internal/profiles/snapshot", "CHAT_PROFILE_RPC_KEY"),
        ("identity", "/internal/profiles/snapshot", "CHAT_WRITE_PROFILE_RPC_KEY"),
    ],
)
async def test_service_credentials_are_limited_to_specific_operations(
    role: str, path: str, key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIMPLECHAT_INTERNAL_TOKEN", "a" * 64)
    monkeypatch.setenv("SIMPLECHAT_PRESENCE_RPC_KEY", "b" * 64)
    monkeypatch.setenv("SIMPLECHAT_" + key, "c" * 64)
    api = create_app(replace(CONFIG, service=role))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api), base_url="http://test"
    ) as client:
        for token in ("a", "b", "c"):
            response = await client.post(path, json={}, headers={"X-Internal-Token": token * 64})
            assert response.status_code == (422 if token == "c" else 403)


def test_chat_write_listener_reserves_one_connection_only_in_chat(monkeypatch):
    monkeypatch.setenv("SIMPLECHAT_DATABASE_URL", CONFIG.database_url)
    monkeypatch.delenv("SIMPLECHAT_CHAT_POOL_SIZE", raising=False)
    assert Settings.from_env("chat").chat_pool_size == 7
    monkeypatch.setenv("SIMPLECHAT_CHAT_POOL_SIZE", "2")
    assert Settings.from_env("chat").chat_pool_size == 2
    monkeypatch.setenv("SIMPLECHAT_CHAT_POOL_SIZE", "1")
    with pytest.raises(ValueError, match="SIMPLECHAT_CHAT_POOL_SIZE"):
        Settings.from_env("chat")
    monkeypatch.setenv("SIMPLECHAT_REFRESH_KEY", CONFIG.refresh_key.hex())
    assert Settings.from_env("identity").chat_pool_size == 15


async def test_chat_write_listener_reconciles_on_connect_and_reconnect(monkeypatch):
    ready = asyncio.Event()
    connections = [MagicMock(), MagicMock()]
    for conn in connections:
        conn.add_listener = AsyncMock()
    connect = AsyncMock(side_effect=connections)
    monkeypatch.setattr(transport.asyncpg, "connect", connect)
    monkeypatch.setattr(transport.dead_letters, "jitter", lambda _: 0)
    worker = asyncio.create_task(transport._listen_chat_write(CONFIG.database_url, ready))
    try:
        async with asyncio.timeout(2):
            for conn in connections:
                await ready.wait()
                ready.clear()
                channel, hint = conn.add_listener.await_args.args
                assert channel == "chat_write_outbox"
                hint(conn, 1, channel, "")
                assert ready.is_set()
                ready.clear()
                if conn is connections[0]:
                    conn.add_termination_listener.call_args.args[0](conn)
    finally:
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker
    assert connect.await_count == 2
    for conn in connections:
        conn.terminate.assert_called_once()

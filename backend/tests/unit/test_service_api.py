from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from simplechat import openapi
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


def test_each_operation_is_exposed_by_exactly_one_service() -> None:
    contract = openapi.contract()
    combined = {}
    for role in ROLES:
        spec = create_app(replace(CONFIG, service=role, push_key=bytes(32))).openapi()
        for path, methods in _operations(spec).items():
            for method, operation in methods.items():
                assert method not in combined.setdefault(path, {}), (method, path)
                combined[path][method] = operation
                assert route_owner(method.upper(), path) == role, (method, path)
    # Only Go serves these GETs in normal operation. The rollback handlers must
    # expose the same contract without changing the owner of the avatar writes.
    fallback = create_app(replace(CONFIG, service="chat", legacy_files=True))
    file_contract = _operations(fallback.openapi())
    for path in (
        "/v1/messages/{message_id}/attachment",
        "/v1/chats/{chat_id}/avatar",
        "/v1/profiles/{account_id}/avatar",
    ):
        assert route_owner("GET", path) == "file-delivery"
        assert "get" not in combined.setdefault(path, {})
        combined[path]["get"] = file_contract[path]["get"]
    assert combined == _operations(contract)
    assert set(combined["/v1/notifications/web"]) == {"get", "put", "delete"}
    assert set(combined["/v1/calls/{call_id}/presented"]) == {"post"}
    assert route_owner("POST", "/internal/web-push/ring") is None
    assert route_owner("POST", "/internal/calls/web-push-claim") is None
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


async def test_chat_rejects_duplicate_credentials_and_fails_closed_on_identity_outage(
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
        for duplicate in headers[-2:]:
            response = await client.post(path, headers=[*headers, duplicate], json=body)
            assert response.status_code == 401
            assert response.json() == {"code": "invalid_session"}
        resolve.assert_not_awaited()
        response = await client.post(path, headers=headers, json=body)
        resolve.assert_awaited_once()
        assert response.status_code == 503
        assert response.json() == {"code": "service_unavailable"}
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["X-Content-Type-Options"] == "nosniff"


@pytest.mark.parametrize("role", ["all", "api", "", "unknown", "file-delivery"])
def test_invalid_role_never_exposes_a_combined_api(role: str) -> None:
    with pytest.raises(ValueError, match="Invalid SIMPLECHAT_SERVICE"):
        replace(CONFIG, service=role)


def test_entry_point_requires_an_explicit_role(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SIMPLECHAT_SERVICE", raising=False)
    with pytest.raises(KeyError, match="SIMPLECHAT_SERVICE"):
        create_service()


def test_invalid_snapshot_mode_rejected_by_inbox_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIMPLECHAT_INBOX_SNAPSHOT", "v2-typo")
    with pytest.raises(ValueError, match="SIMPLECHAT_INBOX_SNAPSHOT"):
        create_app(replace(CONFIG, service="inbox"))
    create_app(replace(CONFIG, service="chat"))


@pytest.mark.parametrize(
    ("owner", "key"),
    [("identity", "SIMPLECHAT_REFRESH_KEY"), ("notifications", "SIMPLECHAT_PUSH_KEY")],
)
def test_keys_are_required_only_by_their_owner(
    monkeypatch: pytest.MonkeyPatch, owner: str, key: str
) -> None:
    monkeypatch.setenv("SIMPLECHAT_DATABASE_URL", CONFIG.database_url)
    monkeypatch.setenv("SIMPLECHAT_REDIS_URL", CONFIG.redis_url)
    monkeypatch.setenv("SIMPLECHAT_PUSH_KEY", "01" * 32)
    monkeypatch.setenv("SIMPLECHAT_REFRESH_KEY", "02" * 32)
    monkeypatch.delenv(key)
    with pytest.raises(ValueError, match=key):
        Settings.from_env(owner)
    monkeypatch.setenv(key, "03" * 32)
    for role in ROLES:
        config = Settings.from_env(role)
        assert bool(config.refresh_key) == (role == "identity")
        assert bool(config.push_key) == (role == "notifications")
        assert bool(config.redis_url) == (role in {"realtime", "presence", "calls"})
        assert bool(config.database_url) == (role not in {"realtime", "calls"})


async def test_go_reader_identity_key_only_authorizes_session_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SIMPLECHAT_INTERNAL_TOKEN", "a" * 64)
    monkeypatch.setenv("SIMPLECHAT_FILES_IDENTITY_RPC_KEY", "b" * 64)
    monkeypatch.setenv("SIMPLECHAT_FILES_RPC_KEY", "c" * 64)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(CONFIG)), base_url="http://test"
    ) as client:
        # Invalid payloads reach request validation only for an authorized caller.
        for path, token, status in (
            ("/internal/resolve", "b", 422),
            ("/internal/profiles", "b", 403),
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
        ("presence", "/internal/presence/renew", "HEARTBEAT_RPC_KEY"),
        ("notifications", "/internal/web-push/ring", "WEB_CALL_RPC_KEY"),
        ("calls", "/internal/calls/web-push-claim", "WEB_CALL_RPC_KEY"),
        ("chat", "/internal/calls/peers", "CALLS_CHAT_RPC_KEY"),
        ("chat", "/internal/calls/group-rights", "CALLS_CHAT_RPC_KEY"),
        ("notifications", "/internal/calls/group-invite", "WEB_CALL_RPC_KEY"),
        ("calls", "/internal/calls/group-verify", "WEB_CALL_RPC_KEY"),
        ("notifications", "/internal/voip/verify", "VOIP_RPC_KEY"),
        ("notifications", "/internal/voip/ring", "VOIP_RPC_KEY"),
        ("chat", "/internal/files/resolve", "FILES_RPC_KEY"),
        ("chat", "/internal/inbox/snapshot", "INBOX_RPC_KEY"),
        ("chat", "/internal/inbox/snapshot-v2", "INBOX_RPC_KEY"),
        ("identity", "/internal/profiles/lookup", "PROFILE_RPC_KEY"),
        ("identity", "/internal/profiles/snapshot", "CHAT_PROFILE_RPC_KEY"),
    ],
)
async def test_service_credentials_are_limited_to_specific_operations(
    role: str, path: str, key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIMPLECHAT_INTERNAL_TOKEN", "a" * 64)
    monkeypatch.setenv("SIMPLECHAT_PRESENCE_RPC_KEY", "b" * 64)
    monkeypatch.setenv("SIMPLECHAT_" + key, "c" * 64)
    api = create_app(replace(CONFIG, service=role, push_key=bytes(32)))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api), base_url="http://test"
    ) as client:
        for token in ("a", "b", "c"):
            response = await client.post(path, json={}, headers={"X-Internal-Token": token * 64})
            assert response.status_code == (422 if token == "c" else 403)

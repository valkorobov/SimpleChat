"""Routing, authorization and retries of the private Session protocol."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from simplechat.bootstrap import directory, transport
from simplechat.bootstrap.settings import Settings
from simplechat.main import create_app
from simplechat.shared.errors import AppError

CONFIG = Settings("postgresql+asyncpg://localhost/test", bytes(32), "identity")
SESSION_KEY = "s" * 64


@pytest.mark.parametrize(
    ("owner", "mode", "key", "error"),
    [
        ("bad", "split", "", "SESSION_OWNER"),
        ("identity", "unknown", "", "INBOX_SESSION_MODE"),
        ("session", "split", SESSION_KEY, "INBOX_SESSION_MODE"),
        ("identity", "combined", "", "SESSION_RPC_KEY"),
        ("session", "combined", "", "SESSION_RPC_KEY"),
    ],
)
def test_invalid_routing_fails_before_serving(monkeypatch, owner, mode, key, error):
    monkeypatch.setenv("SIMPLECHAT_SESSION_OWNER", owner)
    monkeypatch.setenv("SIMPLECHAT_INBOX_SESSION_MODE", mode)
    monkeypatch.setenv("SIMPLECHAT_SESSION_RPC_KEY", key)
    with pytest.raises(ValueError, match=error):
        create_app(replace(CONFIG, service="inbox"))


def test_identity_pool_limit_and_combined_public_contract(monkeypatch):
    monkeypatch.setenv("SIMPLECHAT_DATABASE_URL", CONFIG.database_url)
    monkeypatch.setenv("SIMPLECHAT_REFRESH_KEY", "a" * 64)
    monkeypatch.setenv("SIMPLECHAT_IDENTITY_POOL_SIZE", "7")
    assert Settings.from_env("identity").identity_pool_size == 7
    for limit in ("0", "16"):
        monkeypatch.setenv("SIMPLECHAT_IDENTITY_POOL_SIZE", limit)
        with pytest.raises(ValueError, match="IDENTITY_POOL_SIZE"):
            Settings.from_env("identity")
    config = replace(CONFIG, service="inbox")
    before = create_app(config).openapi()
    monkeypatch.setenv("SIMPLECHAT_SESSION_OWNER", "session")
    monkeypatch.setenv("SIMPLECHAT_INBOX_SESSION_MODE", "combined")
    monkeypatch.setenv("SIMPLECHAT_SESSION_RPC_KEY", SESSION_KEY)
    assert create_app(config).openapi() == before


@pytest.mark.parametrize("name", ["INTERNAL_TOKEN", "INBOX_IDENTITY_RPC_KEY", "INBOX_RPC_KEY"])
def test_combined_credential_cannot_reuse_a_legacy_key(monkeypatch, name):
    monkeypatch.setenv("SIMPLECHAT_" + name, SESSION_KEY)
    monkeypatch.setenv("SIMPLECHAT_SESSION_INBOX_RPC_KEY", SESSION_KEY)
    with pytest.raises(ValueError, match="dedicated"):
        create_app(CONFIG)
    monkeypatch.setenv("SIMPLECHAT_INBOX_SESSION_MODE", "combined")
    monkeypatch.setenv("SIMPLECHAT_SESSION_RPC_KEY", SESSION_KEY)
    with pytest.raises(ValueError, match="dedicated"):
        create_app(replace(CONFIG, service="inbox"))


@pytest.mark.parametrize(
    "url", ["http://session:8000/path", "http://user@example.com", "file:///test"]
)
def test_session_credential_sent_only_to_a_service_origin(monkeypatch, url):
    monkeypatch.setenv("SIMPLECHAT_SESSION_OWNER", "session")
    monkeypatch.setenv("SIMPLECHAT_SESSION_RPC_KEY", SESSION_KEY)
    monkeypatch.setenv("SIMPLECHAT_SESSION_URL", url)
    with pytest.raises(ValueError, match="SESSION_URL"):
        create_app(replace(CONFIG, service="profile"))


async def test_combined_identity_only_accepts_a_single_inbox_key(monkeypatch):
    monkeypatch.setenv("SIMPLECHAT_INTERNAL_TOKEN", "a" * 64)
    monkeypatch.setenv("SIMPLECHAT_INBOX_IDENTITY_RPC_KEY", "b" * 64)
    monkeypatch.setenv("SIMPLECHAT_SESSION_INBOX_RPC_KEY", SESSION_KEY)
    monkeypatch.setenv("SIMPLECHAT_SESSION_STATS", "1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(CONFIG)), base_url="http://identity"
    ) as client:
        for values in ([], ["a" * 64], ["b" * 64], [SESSION_KEY, SESSION_KEY]):
            response = await client.post(
                "/internal/resolve-inbox",
                json={},
                headers=[("X-Internal-Token", key) for key in values],
            )
            assert response.status_code == 403
        headers = {"X-Internal-Token": SESSION_KEY}
        assert (
            await client.post("/internal/resolve-inbox", headers=headers, json={})
        ).status_code == 422
        for path in ("/internal/resolve", "/internal/security-preview", "/internal/profiles"):
            assert (await client.post(path, headers=headers, json={})).status_code == 403
        assert (await client.get("/internal/stats", headers=headers)).status_code == 403


@pytest.mark.parametrize(
    ("owner", "path"),
    [
        ("identity", "/internal/resolve-inbox"),
        ("session", "/internal/resolve-inbox"),
        ("session", "/internal/resolve"),
    ],
)
@pytest.mark.parametrize("activity", [True, False])
async def test_no_fallback_or_duplicate_touch(monkeypatch, owner, path, activity):
    monkeypatch.setenv("SIMPLECHAT_SESSION_RPC_KEY", SESSION_KEY)
    monkeypatch.setenv("SIMPLECHAT_SESSION_URL", "http://session:8000")
    monkeypatch.setenv("SIMPLECHAT_IDENTITY_URL", "http://identity:8000")
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(503)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), headers={"X-Internal-Token": "legacy" * 10}
    ) as client:
        monkeypatch.setattr(transport, "_http", client)
        with pytest.raises(AppError) as error:
            await transport.post(owner, path, {"activity": activity})
        assert error.value.status == 503
        for invalid in ("/internal/profiles/snapshot", "/internal/security-preview"):
            with pytest.raises(ValueError, match="internal destination"):
                await transport.post("session", invalid, {})
        with pytest.raises(ValueError, match="internal destination"):
            await transport.post("chat", path, {})
    assert len(requests) == (1 if activity else 2)
    for request in requests:
        assert str(request.url) == f"http://{owner}:8000{path}"
        assert request.headers.get_list("x-internal-token") == [SESSION_KEY]


@pytest.mark.parametrize("invalid", [{}, {"preview": {"kind": "unknown"}}])
async def test_failed_or_missing_preview_cannot_be_used_as_empty(monkeypatch, invalid):
    sid = uuid4()
    now = datetime.now(UTC)
    session = {
        "account_id": uuid4(),
        "session_id": sid,
        "client": "ios",
        "generation": 1,
        "created_at": now,
        "last_user_activity_at": now,
        "access_expires_at": now + timedelta(minutes=30),
        "revoked_at": None,
    }
    post = AsyncMock(return_value={"session": session, **invalid})
    monkeypatch.setattr(directory, "post", post)
    sessions = directory.InboxSessions()
    with pytest.raises(AppError) as error:
        await sessions.resolve("token", "ios", expected_id=sid)
    assert error.value.status == 503
    with pytest.raises(AppError) as error:
        await sessions.preview(uuid4())
    assert error.value.status == 503
    post.assert_awaited_once()

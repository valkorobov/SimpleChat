from dataclasses import replace

import httpx
import pytest

from simplechat.bootstrap.settings import Settings
from simplechat.main import create_app

CONFIG = Settings("postgresql+asyncpg://localhost/schema", bytes(32))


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


def test_each_operation_is_exposed_by_exactly_one_service(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIMPLECHAT_REDIS_URL", "redis://localhost")
    contract = create_app(CONFIG).openapi()
    combined = {}
    for role in ("identity", "chat", "media", "notifications", "realtime"):
        spec = create_app(replace(CONFIG, service=role, push_key=bytes(32))).openapi()
        assert combined.keys().isdisjoint(spec["paths"])
        combined.update(_operations(spec))
    assert combined == _operations(contract)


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

"""No connection to Apple, no production key material needed."""

import asyncio
import logging
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ec import SECP256R1, generate_private_key
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

from simplechat.notifications.application.delivery import Outcome
from simplechat.notifications.infrastructure.apns import APNs


def test_environment_is_all_or_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    values = {
        "ENVIRONMENT": "production",
        "TEAM_ID": "1234567890",
        "KEY_ID": "ABCDEFGHIJ",
        "BUNDLE_ID": "example.chat",
        "KEY_FILE": str(tmp_path / "test.p8"),
    }
    for name in values:
        monkeypatch.delenv(f"SIMPLECHAT_APNS_{name}", raising=False)
    assert APNs.from_env() is None
    monkeypatch.setenv("SIMPLECHAT_APNS_ENVIRONMENT", "sandbox")
    with pytest.raises(ValueError, match="Incomplete"):
        APNs.from_env()
    for name, value in values.items():
        monkeypatch.setenv(f"SIMPLECHAT_APNS_{name}", value)
    with pytest.raises(ValueError, match="Unable"):
        APNs.from_env()
    key = generate_private_key(SECP256R1())
    Path(values["KEY_FILE"]).write_bytes(
        key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    )
    provider = APNs.from_env()
    assert provider is not None and provider.host == "api.push.apple.com"
    asyncio.run(provider.close())


async def test_apns_request_signature_rotation_and_token_redaction(
    caplog: pytest.LogCaptureFixture,
) -> None:
    key = generate_private_key(SECP256R1())
    requests = []
    token = "c3" * 32

    async def accept(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200)

    provider = APNs(
        "sandbox",
        "1234567890",
        "ABCDEFGHIJ",
        "example.chat",
        key,
        transport=httpx.MockTransport(accept),
    )
    job_id = uuid4()
    with (
        caplog.at_level(logging.INFO),
        patch(
            "simplechat.notifications.infrastructure.apns.time.time", side_effect=[1000, 3699, 3700]
        ),
    ):
        for _ in range(3):
            assert await provider.send(job_id, token, {}) == Outcome()
    first, second, third = requests
    assert (
        first.method == "POST"
        and first.url == f"https://api.sandbox.push.apple.com/3/device/{token}"
    )
    assert first.headers["apns-topic"] == "example.chat"
    assert first.headers["apns-id"] == str(job_id)
    assert first.headers["apns-push-type"] == "alert"
    assert first.headers["apns-expiration"] == "0"
    bearer = first.headers["authorization"]
    assert bearer == second.headers["authorization"] and bearer != third.headers["authorization"]
    encoded = bearer.removeprefix("bearer ")
    assert jwt.get_unverified_header(encoded)["kid"] == "ABCDEFGHIJ"
    assert jwt.decode(encoded, key.public_key(), algorithms=["ES256"]) == {
        "iss": "1234567890",
        "iat": 1000,
    }
    assert token not in caplog.text and encoded not in caplog.text
    await provider.close()


@pytest.mark.parametrize(
    ("status", "reason", "outcome"),
    [
        (410, "Unregistered", Outcome("invalid_token", invalid=True)),
        (400, "BadDeviceToken", Outcome("invalid_token", invalid=True)),
        (400, "DeviceTokenNotForTopic", Outcome("invalid_token", invalid=True)),
        (403, "Forbidden", Outcome("apns_403")),
        (403, "ExpiredProviderToken", Outcome("expired_provider_token", retry=True)),
        (429, "TooManyRequests", Outcome("apns_429", retry=True)),
        (503, "ServiceUnavailable", Outcome("apns_503", retry=True, minimum_delay=900)),
        (0, None, Outcome("transport", retry=True)),
    ],
)
async def test_provider_errors(status: int, reason: str | None, outcome: Outcome) -> None:
    async def reject(request: httpx.Request) -> httpx.Response:
        if status == 0:
            raise httpx.ReadTimeout("timeout")
        return httpx.Response(status, json={"reason": reason})

    provider = APNs(
        "production",
        "1234567890",
        "ABCDEFGHIJ",
        "example.chat",
        generate_private_key(SECP256R1()),
        transport=httpx.MockTransport(reject),
    )
    assert await provider.send(uuid4(), "ab" * 32, {}) == outcome
    await provider.close()

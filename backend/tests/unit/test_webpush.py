"""Exercise the actual VAPID/ECE adapter without sending to a public push service."""

import asyncio
import base64
import json
import os
import socket
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from uuid import uuid4

import http_ece
import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from simplechat.notifications.application.web import WebSubscription
from simplechat.notifications.infrastructure.webpush import WebPush, _delay

HOST = "fcm.googleapis.com"
CONTACT = "mailto:operator@example.org"
START = datetime(2026, 12, 27, tzinfo=UTC)


def b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def public(key):
    return b64(key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint))


def browser(endpoint=f"https://{HOST}/wp/secret"):
    key = ec.generate_private_key(ec.SECP256R1())
    auth = os.urandom(16)
    return key, auth, WebSubscription(endpoint, public(key), b64(auth))


def dns(monkeypatch, *addresses):
    async def resolve(host, port, **kwargs):
        assert port == 443
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (ip, port)) for ip in addresses]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)


async def test_real_encryption_vapid_rotation_and_limits(monkeypatch):
    client, auth, sub = browser()
    assert WebSubscription.decode(sub.encode()) == sub
    assert "secret" not in repr(sub)
    old, active = (ec.generate_private_key(ec.SECP256R1()) for _ in range(2))
    dns(monkeypatch, "2606:4700:4700::1111", "1.1.1.1")
    received = []

    async def mock(request):
        assert request.url.host == "1.1.1.1"
        assert request.extensions["sni_hostname"] == request.headers["host"] == HOST
        assert request.url.path == "/wp/secret"
        assert "cookie" not in request.headers and "x-simplechat-client" not in request.headers
        assert request.headers["ttl"] == ("300" if not received else "45")
        assert request.headers["content-encoding"] == "aes128gcm"
        auth_header = request.headers["authorization"]
        assert auth_header.startswith("vapid t=")
        token, point = auth_header.removeprefix("vapid t=").split(", k=")
        assert point == public(old)
        claims = jwt.decode(
            token, old.public_key(), algorithms=["ES256"], audience="https://" + HOST
        )
        assert claims["sub"] == CONTACT
        assert b"private text" not in request.content and len(request.content) <= 4096
        raw = http_ece.decrypt(
            request.content, private_key=client, auth_secret=auth, version="aes128gcm"
        )
        received.append(json.loads(raw))
        return httpx.Response(201)

    sender = WebPush(
        subject=CONTACT,
        keys={"old": old, "active": active},
        key_id="active",
        enabled_since=START,
        transport=httpx.MockTransport(mock),
    )
    assert sender.policy.public_key == public(active)
    data = {"kind": "message", "title": "Анна", "body": "private text"}
    assert (await sender.send(sub, "old", data, 500)).error is None
    assert (await sender.send(sub, "old", {**data, "body": "я" * 2500}, 45)).error is None
    assert received == [data, {"kind": "message"}]
    assert (await sender.send(sub, "revoked", data, 30)).error == "web_authorization"
    assert (await sender.send(sub, "old", data, 0)).error == "web_expired"
    await sender.close()


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://fcm.googleapis.com/a",
        "https://fcm.googleapis.com.example.org/a",
        "https://fcm.googleapis.com@bad.example/a",
        "https://fcm.googleapis.com:444/a",
        "https://fcm.googleapis.com/a#b",
        "https://fcm.googleapis.com/abc\n",
        "https://push.apple.com/3/device/secret",
        "https://localhost/a",
        "https://[::1]/a",
        "https://fcm.googleapis.com/" + "a" * 2048,
    ],
)
def test_reject_untrusted_provider(endpoint):
    with pytest.raises(ValueError):
        browser(endpoint)[2].validate()


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://web.push.apple.com/Q",
        "https://updates.push.services.mozilla.com/wpush/v2/x",
        "https://wns2-abc.notify.windows.com/w/?token=xyz",
        "https://fcm.googleapis.com/fcm/send/z",
    ],
)
def test_expected_provider(endpoint):
    browser(endpoint)[2].validate()


async def test_provider_errors_no_redirects_no_private_connection(monkeypatch, caplog):
    sent = []
    statuses = iter([307, 400, 401, 403, 404, 410, 429, 500, 404])

    async def respond(request):
        sent.append(request)
        return httpx.Response(
            next(statuses),
            headers={
                "Location": "https://example.net",
                "Retry-After": "42",
            },
            text="private provider details",
        )

    sender = WebPush(
        subject=CONTACT,
        keys={"a": ec.generate_private_key(ec.SECP256R1())},
        key_id="a",
        enabled_since=START,
        transport=httpx.MockTransport(respond),
    )
    sub = browser()[2]
    for ip in ("127.0.0.1", "::1", "169.254.169.254", "10.0.0.1", "224.0.0.1"):
        dns(monkeypatch, "1.1.1.1", ip)
        assert (await sender.send(sub, "a", {}, 10)).error == "web_invalid_request"
    assert not sent
    dns(monkeypatch, "1.1.1.1")
    results = [await sender.send(sub, "a", {}, 10) for _ in range(8)]
    assert len(sent) == 8
    assert not any(r.retry or r.invalid for r in results[:4])
    assert results[2].error == results[3].error == "web_authorization"
    assert results[4].invalid and results[5].invalid
    assert all(r.retry and r.minimum_delay == 42 for r in results[6:])
    apple = await sender.send(browser("https://web.push.apple.com/abc")[2], "a", {}, 10)
    assert not apple.invalid and apple.error == "web_404"
    assert "private provider details" not in repr(results) + caplog.text
    assert sub.endpoint not in caplog.text
    assert 58 <= _delay(format_datetime(datetime.now(UTC) + timedelta(seconds=60))) <= 61
    assert _delay("not a date") == 0
    await sender.close()


async def test_pilot_configuration(monkeypatch, tmp_path):
    account = uuid4()
    key = ec.generate_private_key(ec.SECP256R1())
    (tmp_path / "key1.pem").write_bytes(
        key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    )
    for name, value in {
        "MODE": "off",
        "KEY_ID": "key1",
        "SUBJECT": CONTACT,
        "KEYS_DIR": str(tmp_path),
        "ENABLED_SINCE": START.isoformat(),
        "ACCOUNTS": "",
    }.items():
        monkeypatch.setenv("SIMPLECHAT_WEB_PUSH_" + name, value)
    assert WebPush.from_env() is None
    monkeypatch.setenv("SIMPLECHAT_WEB_PUSH_MODE", "pilot")
    assert WebPush.from_env() is None
    monkeypatch.setenv("SIMPLECHAT_WEB_PUSH_ACCOUNTS", str(account))
    sender = WebPush.from_env()
    assert sender and sender.policy.allows(account, START)
    assert not sender.policy.allows(uuid4())
    assert not sender.policy.allows(account, START - timedelta(microseconds=1))
    await sender.close()
    monkeypatch.setenv("SIMPLECHAT_WEB_PUSH_MODE", "on")
    sender = WebPush.from_env()
    assert sender and sender.policy.allows(uuid4())
    await sender.close()

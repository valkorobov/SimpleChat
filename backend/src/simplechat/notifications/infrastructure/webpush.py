"""RFC 8030, 8291 and 8292. No cookies, proxy discovery, redirects or URL logging."""

import asyncio
import base64
import ipaddress
import json
import logging
import os
import re
import socket
import time
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from uuid import UUID

import http_ece
import httpx
import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    PublicFormat,
    load_pem_private_key,
)

from simplechat.notifications.application.delivery import Outcome
from simplechat.notifications.application.web import WebPolicy, WebSubscription

logger = logging.getLogger(__name__)
_KEY_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _public(key: ec.EllipticCurvePrivateKey) -> str:
    raw = key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _encrypt(subscription: WebSubscription, payload: dict[str, object]) -> bytes:
    public, auth = subscription.keys()
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    # A single record fits in 4096 bytes including the header, delimiter and tag.
    if len(raw) > 3993:
        neutral = {k: v for k, v in payload.items() if k not in ("title", "body")}
        raw = json.dumps(neutral, separators=(",", ":")).encode()
    if len(raw) > 3993:
        raise ValueError("Invalid push payload")
    return bytes(
        http_ece.encrypt(
            raw,
            version="aes128gcm",
            private_key=ec.generate_private_key(ec.SECP256R1()),
            dh=public,
            auth_secret=auth,
        )
    )


async def _destination(host: str) -> str:
    # Pin a public IP on this request. A second DNS lookup after validation
    # would let the destination change before the TLS handshake.
    results = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not results:
        raise OSError("Unresolved push service")
    addresses = [ipaddress.ip_address(row[4][0]) for row in results]
    if any(not addr.is_global or addr.is_multicast for addr in addresses):
        raise ValueError("Invalid push destination")
    # Prefer IPv4 when a container has DNS but no IPv6 route.
    return str(min(addresses, key=lambda a: a.version))


def _delay(value: str) -> int:
    if value.isascii() and value.isdigit() and len(value) <= 10:
        return min(int(value), 86400)
    try:
        until = parsedate_to_datetime(value)
        if until.tzinfo is not None:
            return min(86400, max(0, int(until.timestamp() - time.time()) + 1))
    except (ValueError, TypeError, OSError, OverflowError):
        pass
    return 0


class WebPush:
    def __init__(
        self,
        *,
        subject: str,
        keys: dict[str, ec.EllipticCurvePrivateKey],
        key_id: str,
        enabled_since: datetime,
        accounts: frozenset[UUID] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not re.fullmatch(r"mailto:[^\s@]+@[^\s@]+|https://[a-zA-Z0-9.-]+(?:/\S*)?", subject):
            raise ValueError("VAPID requires an operator contact")
        if enabled_since.tzinfo is None or accounts == frozenset():
            raise ValueError("Missing web push activation time zone or pilot accounts")
        if key_id not in keys or not all(
            _KEY_ID.fullmatch(name) and isinstance(key.curve, ec.SECP256R1)
            for name, key in keys.items()
        ):
            raise ValueError("Missing or invalid VAPID key")
        self.policy = WebPolicy(key_id, _public(keys[key_id]), enabled_since, accounts)
        self.subject = subject
        self.keys = keys
        # The network URL uses the validated IP. Do not reuse a TLS connection
        # across origins which happen to resolve to the same IP address.
        self.transport = transport or httpx.AsyncHTTPTransport(
            trust_env=False, http2=False, limits=httpx.Limits(max_keepalive_connections=0)
        )

    @classmethod
    def from_env(cls) -> "WebPush | None":
        def setting(name: str) -> str:
            return os.getenv("SIMPLECHAT_WEB_PUSH_" + name, "").strip()

        mode = setting("MODE") or "off"
        if mode == "off":
            return None
        try:
            directory = Path(setting("KEYS_DIR"))
            if mode not in ("on", "pilot") or not directory.is_absolute():
                raise ValueError("Invalid web push settings")
            keys = {}
            for path in directory.glob("*.pem"):
                key = load_pem_private_key(path.read_bytes(), password=None)
                if not isinstance(key, ec.EllipticCurvePrivateKey):
                    raise ValueError("Expected a VAPID signing key")
                keys[path.stem] = key
            accounts = None
            if mode == "pilot":
                accounts = frozenset(UUID(item.strip()) for item in setting("ACCOUNTS").split(","))
            return cls(
                subject=setting("SUBJECT"),
                keys=keys,
                key_id=setting("KEY_ID"),
                enabled_since=datetime.fromisoformat(setting("ENABLED_SINCE")),
                accounts=accounts,
            )
        except (ValueError, TypeError, OSError, UnsupportedAlgorithm):
            # A broken optional channel must not disable APNs or call signalling.
            logger.error("Web Push disabled: check mode, pilot, UTC start time and VAPID settings")
            return None

    async def close(self) -> None:
        await self.transport.aclose()

    async def send(
        self, subscription: WebSubscription, key_id: str, payload: dict[str, object], ttl: int
    ) -> Outcome:
        key = self.keys.get(key_id)
        if key is None:
            return Outcome("web_authorization")
        if ttl <= 0:
            return Outcome("web_expired")
        try:
            subscription.validate()
            url = httpx.URL(subscription.endpoint)
            body = _encrypt(subscription, payload)
            token = jwt.encode(
                {"aud": "https://" + url.host, "exp": int(time.time()) + 3600, "sub": self.subject},
                key,
                algorithm="ES256",
            )
            ip = await _destination(url.host)
            request = httpx.Request(
                "POST",
                url.copy_with(host=ip),
                content=body,
                headers={
                    "host": url.host,
                    "authorization": f"vapid t={token}, k={_public(key)}",
                    "content-type": "application/octet-stream",
                    "content-encoding": "aes128gcm",
                    "ttl": str(min(300, ttl)),
                    **({"urgency": "high"} if payload.get("kind") == "incoming_call" else {}),
                },
                extensions={"sni_hostname": url.host, "timeout": httpx.Timeout(8).as_dict()},
            )
            response = await self.transport.handle_async_request(request)
            try:
                status = response.status_code
                retry_after = response.headers.get("retry-after", "")
            finally:
                await response.aclose()
        except (httpx.TransportError, OSError):
            return Outcome("web_transport", retry=True)
        except (httpx.InvalidURL, ValueError, http_ece.ECEException):
            return Outcome("web_invalid_request")
        if 200 <= status < 300:
            return Outcome()
        if status == 410 or (status == 404 and not url.host.endswith(".push.apple.com")):
            return Outcome("web_unsubscribed", invalid=True)
        if status in (401, 403):
            return Outcome("web_authorization")
        retry = status in (408, 429) or 500 <= status < 600
        return Outcome(
            f"web_{status}", retry=retry, minimum_delay=_delay(retry_after) if retry else 0
        )

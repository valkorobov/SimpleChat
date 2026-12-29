"""HTTP/2 token-based APNs transport. Never log the request URL or headers."""

import os
import re
import time
from pathlib import Path
from typing import Literal
from uuid import UUID

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric.ec import SECP256R1, EllipticCurvePrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from simplechat.notifications.application.delivery import Outcome


class APNs:
    def __init__(
        self,
        environment: str,
        team_id: str,
        key_id: str,
        bundle_id: str,
        signing_key: EllipticCurvePrivateKey,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if environment not in {"sandbox", "production"}:
            raise ValueError("Invalid SIMPLECHAT_APNS_ENVIRONMENT")
        if not all(re.fullmatch(r"[A-Z0-9]{10}", item) for item in (team_id, key_id)):
            raise ValueError("Invalid APNs Team ID or Key ID")
        if not re.fullmatch(r"[A-Za-z0-9.-]{1,255}", bundle_id):
            raise ValueError("Invalid APNs bundle ID")
        self.host = (
            "api.sandbox.push.apple.com" if environment == "sandbox" else "api.push.apple.com"
        )
        self.topic = bundle_id
        self.key_id = key_id
        self.team_id = team_id
        self.key = signing_key
        self.issued = 0
        self.bearer = ""
        # httpx.AsyncClient logs the URL with a device token at INFO level. Use
        # its pooled HTTP/2 transport directly and never follow redirects.
        self.transport = transport or httpx.AsyncHTTPTransport(
            http1=False, http2=True, trust_env=False
        )

    @classmethod
    def from_env(cls) -> "APNs|None":
        env, team, kid, topic, path = [
            os.getenv(f"SIMPLECHAT_APNS_{name}", "")
            for name in ("ENVIRONMENT", "TEAM_ID", "KEY_ID", "BUNDLE_ID", "KEY_FILE")
        ]
        if not any((env, team, kid, topic, path)):
            return None
        if not all((env, team, kid, topic, path)) or not Path(path).is_absolute():
            raise ValueError("Incomplete APNs settings or relative signing key path")
        try:
            signing_key = load_pem_private_key(Path(path).read_bytes(), password=None)
        except (ValueError, TypeError, OSError):
            raise ValueError("Unable to read APNs signing key") from None
        if not isinstance(signing_key, EllipticCurvePrivateKey) or not isinstance(
            signing_key.curve, SECP256R1
        ):
            raise ValueError("APNs requires a P-256 signing key")
        return cls(env, team, kid, topic, signing_key)

    def _jwt(self) -> str:
        now = int(time.time())
        if not self.bearer or now - self.issued >= 2700:
            self.bearer = jwt.encode(
                {"iss": self.team_id, "iat": now},
                self.key,
                algorithm="ES256",
                headers={"kid": self.key_id},
            )
            self.issued = now
        return self.bearer

    async def close(self) -> None:
        await self.transport.aclose()

    async def send(self, job_id: UUID, token: str, payload: dict[str, object]) -> Outcome:
        return await self._send(job_id, token, payload, "alert")

    async def send_voip(
        self, delivery_id: UUID, token: str, call_id: UUID, expires_at: str, video: bool = False
    ) -> Outcome:
        # VoIP is only for live invitations. Keep even the caller's name off the wire.
        payload: dict[str, object] = {"aps": {}, "call_id": str(call_id), "expires_at": expires_at}
        if video:
            payload["requested_media"] = "video"
        return await self._send(delivery_id, token, payload, "voip")

    async def send_admission(
        self, delivery_id: UUID, token: str, approved_until: int | None, *, alert: bool
    ) -> Outcome:
        # A token belongs to a locally started waiting activity. No user names,
        # meeting identifiers, deep links, or push-to-start credentials.
        now = int(time.time())
        deadline = max(approved_until or 0, now)
        approved = deadline > now
        aps: dict[str, object] = {
            "timestamp": now,
            "event": "update" if approved else "end",
            "content-state": {
                "status": "approved" if approved else "ended",
                "expiresAt": deadline,
            },
            "stale-date": deadline,
        }
        if approved and alert:
            aps["alert"] = {"title": "SimpleChat", "body": "Вход в звонок разрешён"}
        elif not approved:
            aps["dismissal-date"] = now - 1
        return await self._send(
            delivery_id,
            token,
            {"aps": aps},
            "liveactivity",
            expiration=deadline if approved else 0,
        )

    async def _send(
        self,
        job_id: UUID,
        token: str,
        payload: dict[str, object],
        kind: Literal["alert", "voip", "liveactivity"],
        *,
        expiration: int = 0,
    ) -> Outcome:
        suffix = {"alert": "", "voip": ".voip", "liveactivity": ".push-type.liveactivity"}[kind]
        request = httpx.Request(
            "POST",
            f"https://{self.host}/3/device/{token}",
            headers={
                "authorization": f"bearer {self._jwt()}",
                "apns-id": str(job_id),
                "apns-topic": self.topic + suffix,
                "apns-push-type": kind,
                "apns-priority": "10",
                "apns-expiration": str(expiration),
            },
            json=payload,
            extensions={"timeout": httpx.Timeout(8).as_dict()},
        )
        try:
            response = await self.transport.handle_async_request(request)
            try:
                await response.aread()
            finally:
                await response.aclose()
        except (httpx.TransportError, OSError):
            return Outcome("transport", retry=True)
        status = response.status_code
        if status == 200:
            return Outcome()
        try:
            body = response.json()
        except ValueError:
            body = None
        reason = body.get("reason") if isinstance(body, dict) else None
        if status == 410 or (
            status == 400 and reason in ("BadDeviceToken", "DeviceTokenNotForTopic")
        ):
            return Outcome("invalid_token", invalid=True)
        if status == 403 and reason == "ExpiredProviderToken":
            self.bearer = ""
            return Outcome("expired_provider_token", retry=True)
        # Never persist arbitrary response content, even on provider errors.
        return Outcome(
            f"apns_{status}",
            retry=status == 429 or status >= 500,
            minimum_delay=900 if status >= 500 else 0,
        )

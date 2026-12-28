"""Public pilot settings shared with Realtime and Notifications. TURN belongs to Calls."""

import base64
import hashlib
import hmac
import logging
import os
import re
import secrets
from dataclasses import dataclass, field, replace
from time import time
from typing import TYPE_CHECKING, Self
from uuid import UUID

if TYPE_CHECKING:
    from simplechat.calls.api.models import IceServer
    from simplechat.calls.domain import Room


def _pilot_accounts(name: str) -> frozenset[UUID]:
    return frozenset(UUID(a.strip()) for a in os.getenv(name, "").split(",") if a.strip())


@dataclass(frozen=True)
class CallPilot:
    enabled: bool = False
    accounts: frozenset[UUID] = frozenset()
    video: bool = False
    video_accounts: frozenset[UUID] = frozenset()
    web_call_push: bool = False

    @classmethod
    def load(cls) -> Self:
        if os.getenv("SIMPLECHAT_CALLS") != "1":
            return cls()
        try:
            return cls._enabled()
        except ValueError:
            logging.getLogger(__name__).error("Calls disabled: invalid call or TURN configuration")
            return cls()

    @classmethod
    def _enabled(cls) -> Self:
        accounts = _pilot_accounts("SIMPLECHAT_CALLS_ACCOUNTS")
        try:
            video_accounts = _pilot_accounts("SIMPLECHAT_VIDEO_CALLS_ACCOUNTS")
            video = os.getenv("SIMPLECHAT_VIDEO_CALLS") == "1"
        except ValueError:
            logging.getLogger(__name__).error("Video disabled: invalid video pilot list")
            video_accounts = frozenset()
            video = False
        return cls(
            enabled=True,
            accounts=accounts,
            video=video,
            video_accounts=video_accounts,
            web_call_push=os.getenv("SIMPLECHAT_WEB_CALL_PUSH") == "1",
        )

    def supports(self, uid: UUID) -> bool:
        return self.enabled and (not self.accounts or uid in self.accounts)

    def supports_video(self, uid: UUID) -> bool:
        return (
            self.video
            and self.supports(uid)
            and (not self.video_accounts or uid in self.video_accounts)
        )

    def video_pair(self, caller: UUID, recipient: UUID) -> bool:
        return self.supports_video(caller) and self.supports_video(recipient)


@dataclass(frozen=True)
class CallConfig(CallPilot):
    urls: tuple[str, ...] = ()
    secret: str = field(default="", repr=False)
    relay_only: bool = False
    media_v2: bool = False

    @classmethod
    def _enabled(cls) -> Self:
        pilot = super()._enabled()
        urls = tuple(
            u.strip() for u in os.getenv("SIMPLECHAT_TURN_URLS", "").split(",") if u.strip()
        )
        secret = os.getenv("SIMPLECHAT_TURN_SECRET", "")
        relay = os.getenv("SIMPLECHAT_TURN_RELAY_ONLY", "")
        if relay not in ("", "0", "1"):
            raise ValueError("Invalid SIMPLECHAT_TURN_RELAY_ONLY")
        for url in urls:
            match = re.fullmatch(
                r"(?:stun|turn|turns):(?:[a-zA-Z0-9.-]+|\[[0-9a-fA-F:]+\])"
                r"(?::([0-9]{1,5}))?(?:\?transport=(?:udp|tcp))?",
                url,
            )
            if not match or not 1 <= int(match.group(1) or "3478") <= 65535:
                raise ValueError("Invalid SIMPLECHAT_TURN_URLS")
        turn = any(u.startswith("turn") for u in urls)
        if (relay == "1" and not turn) or (turn and (len(secret) < 32 or not secret.isascii())):
            raise ValueError("TURN requires URLs and SIMPLECHAT_TURN_SECRET")
        return replace(
            pilot,
            urls=urls,
            secret=secret,
            relay_only=relay == "1",
            media_v2=pilot.video and os.getenv("SIMPLECHAT_CALL_MEDIA_V2") == "1",
        )

    def supports_media_v2(self, room: "Room") -> bool:
        return (
            self.media_v2
            and room.video_enabled
            and self.video_pair(room.caller.account, room.recipient)
        )

    def ice_servers(self) -> list["IceServer"]:
        from simplechat.calls.api.models import IceServer

        servers = []
        stun = [u for u in self.urls if u.startswith("stun:")]
        if stun and not self.relay_only:
            servers.append(IceServer(urls=stun))
        turn = [u for u in self.urls if u.startswith("turn")]
        if turn:
            # coturn TURN REST ephemeral password. No account or call ids.
            name = f"{int(time()) + 3600}:{secrets.token_urlsafe(16)}"
            password = base64.b64encode(
                hmac.digest(self.secret.encode(), name.encode(), hashlib.sha1)
            ).decode()
            servers.append(IceServer(urls=turn, username=name, credential=password))
        return servers

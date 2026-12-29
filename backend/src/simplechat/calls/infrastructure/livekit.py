"""Only the server holds RoomService credentials. A client gets one room and identity."""

import base64
import hashlib
import hmac
import os
from dataclasses import dataclass, field
from time import time
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
import jwt

from simplechat.calls.domain.groups import Meeting, Seat
from simplechat.shared.errors import AppError


@dataclass(frozen=True)
class GroupPolicy:
    enabled: bool = False
    video: bool = False
    external: bool = False
    guests: bool = False
    screen: bool = False
    invites: bool = False
    call_activities: bool = False
    limit: int = 8
    maximum: int = 4
    accounts: frozenset[UUID] = frozenset()
    chats: frozenset[UUID] = frozenset()
    url: str = ""
    internal: str = ""
    gateway: str = ""
    key: str = ""
    secret: str = field(default="", repr=False)
    guard: str = field(default="", repr=False)

    @classmethod
    def load(cls) -> "GroupPolicy":
        def env(name: str) -> str:
            return os.getenv("SIMPLECHAT_" + name, "").strip()

        def flag(name: str) -> bool:
            return env("GROUP_" + name) == "1"

        def ids(name: str) -> frozenset[UUID]:
            return frozenset(UUID(x.strip()) for x in env("GROUP_" + name).split(",") if x.strip())

        if not flag("CALLS"):
            return cls()
        try:
            url, internal, gateway = (
                env(name).rstrip("/") for name in ("LIVEKIT_URL", "LIVEKIT_INTERNAL", "SFU_GATEWAY")
            )
            key, secret, guard = env("LIVEKIT_KEY"), env("LIVEKIT_SECRET"), env("SFU_SECRET")
            limit, maximum = int(env("GROUP_LIMIT") or 8), int(env("GROUP_MAX_ROOMS") or 4)
            public = urlsplit(url)
            addresses = [urlsplit(x) for x in (internal, gateway)]
            if (
                not public.hostname
                or any(
                    x.username is not None
                    or x.password is not None
                    or x.query
                    or x.fragment
                    or x.port == 0
                    or not x.hostname
                    for x in [public, *addresses]
                )
                or any(c.isspace() for c in url + internal + gateway)
                or not (
                    public.scheme == "wss"
                    or (
                        public.scheme == "ws"
                        and public.hostname in {"localhost", "127.0.0.1", "::1"}
                    )
                )
                or any(x.scheme not in {"http", "https"} for x in addresses)
                or not key
                or min(len(secret), len(guard)) < 32
                or not secret.isascii()
                or not guard.isascii()
                or guard == secret
                or not 2 <= limit <= 8
                or not 1 <= maximum <= 100
            ):
                return cls()
            return cls(
                enabled=True,
                video=flag("VIDEO"),
                external=flag("EXTERNAL"),
                guests=flag("GUESTS"),
                screen=flag("SCREEN"),
                invites=flag("INVITES"),
                call_activities=env("CALL_ACTIVITIES") == "1",
                limit=limit,
                maximum=maximum,
                accounts=ids("ACCOUNTS"),
                chats=ids("CHATS"),
                url=url,
                internal=internal,
                gateway=gateway,
                key=key,
                secret=secret,
                guard=guard,
            )
        except ValueError:
            return cls()

    def creator(self, account: UUID, chat: UUID | None) -> bool:
        return (not self.accounts or account in self.accounts) and (
            not chat or not self.chats or chat in self.chats
        )

    def derive(self, purpose: str) -> str:
        return hmac.digest(self.guard.encode(), purpose.encode(), "sha256").hex()


class LiveKit:
    def __init__(self, config: GroupPolicy) -> None:
        self.config = config
        self._http: httpx.AsyncClient | None = None

    @property
    def http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=3, trust_env=False)
        return self._http

    async def close(self) -> None:
        if self._http:
            await self._http.aclose()
            self._http = None

    def jwt(self, grants: dict[str, object], identity: str = "") -> str:
        now = int(time())
        return jwt.encode(
            {
                "iss": self.config.key,
                "sub": identity,
                "jti": str(uuid4()),
                "nbf": now - 5,
                "exp": now + 30,
                "video": grants,
            },
            self.config.secret,
            algorithm="HS256",
        )

    def permission(self, screen: bool) -> dict[str, object]:
        sources = ["microphone"]
        if self.config.video:
            sources.append("camera")
        if screen and self.config.screen:
            sources.append("screen_share")
        return {
            "canSubscribe": True,
            "canPublish": True,
            "canPublishData": False,
            "canPublishSources": sources,
            "canUpdateOwnMetadata": False,
        }

    def ticket(self, room: Meeting, seat: Seat) -> str:
        return self.jwt(
            {
                "roomJoin": True,
                "room": "sc-" + str(room.id),
                **self.permission(room.screen == seat.id and bool(room.viewers)),
            },
            str(seat.id),
        )

    def verify(self, raw: bytes, authorization: str) -> None:
        try:
            claims = jwt.decode(
                authorization.removeprefix("Bearer "),
                self.config.secret,
                algorithms=["HS256"],
                issuer=self.config.key,
                options={"require": ["exp", "sha256"]},
            )
            expected = base64.b64encode(hashlib.sha256(raw).digest())
            if not hmac.compare_digest(str(claims["sha256"]).encode(), expected):
                raise ValueError
        except (ValueError, jwt.InvalidTokenError):
            raise AppError("forbidden", 403) from None

    async def ready(self) -> bool:
        try:
            result = await self.http.get(self.config.gateway + "/health", timeout=1.5)
            return result.is_success
        except httpx.HTTPError:
            return False

    async def rpc(self, method: str, room: UUID, **values: object) -> dict[str, Any]:
        name = "sc-" + str(room)
        grant: dict[str, object] = (
            {"roomCreate": True} if method == "DeleteRoom" else {"roomAdmin": True, "room": name}
        )
        try:
            result = await self.http.post(
                self.config.internal + "/twirp/livekit.RoomService/" + method,
                json={"room": name, **values},
                headers={"Authorization": "Bearer " + self.jwt(grant)},
            )
            if result.status_code == 404 and method in {
                "DeleteRoom",
                "RemoveParticipant",
                "ListParticipants",
            }:
                return {}
            result.raise_for_status()
            body = result.json()
            if isinstance(body, dict):
                return body
        except (httpx.HTTPError, ValueError):
            pass
        raise AppError("room_unavailable", 503)

    async def audience(self, room: Meeting) -> list[dict[str, Any]]:
        result = await self.rpc("ListParticipants", room.id)
        return list(result.get("participants", []))

    @staticmethod
    def screen_permission(person: dict[str, Any]) -> bool | None:
        # LiveKit may return named protobuf enums or their numeric values.
        permission = person.get("permission")
        if not isinstance(permission, dict):
            return None
        if not permission.get("canPublish", permission.get("can_publish", False)):
            return False
        sources = permission.get("canPublishSources", permission.get("can_publish_sources"))
        # An empty source filter allows publishing every source.
        return not sources or any(s in ("SCREEN_SHARE", "screen_share", 3) for s in sources)

    async def mute(self, room: Meeting, target: UUID) -> None:
        for p in await self.audience(room):
            if p["identity"] == str(target):
                for track in p.get("tracks", []):
                    if track.get("source") in {"MICROPHONE", 2}:
                        await self.rpc(
                            "MutePublishedTrack",
                            room.id,
                            identity=str(target),
                            track_sid=track["sid"],
                            muted=True,
                        )

    async def share(self, room: Meeting, target: UUID, enabled: bool) -> None:
        permission = self.permission(enabled)
        sources = permission.pop("canPublishSources")
        assert isinstance(sources, list)
        permission["canPublishSources"] = [s.upper() for s in sources]
        await self.rpc("UpdateParticipant", room.id, identity=str(target), permission=permission)

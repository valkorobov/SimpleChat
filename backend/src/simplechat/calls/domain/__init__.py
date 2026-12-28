"""Immutable participants and call state shared by the lifecycle and signaling."""

import hashlib
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from simplechat.shared.errors import AppError

RING = 30
LEASE = 25
type Side = Literal["caller", "callee"]
type Media = Literal["audio", "video"]


@dataclass(frozen=True)
class Endpoint:
    account: UUID
    session: UUID
    client: Literal["web", "ios"]
    binding: str

    @classmethod
    def bind(cls, account: UUID, session: UUID, web: bool, endpoint: UUID) -> "Endpoint":
        return cls(
            account=account,
            session=session,
            client="web" if web else "ios",
            binding=hashlib.sha256(endpoint.bytes).hexdigest(),
        )


@dataclass(frozen=True, kw_only=True)
class Room:
    id: UUID
    chat: UUID
    membership: UUID
    caller: Endpoint
    recipient: UUID
    callee: Endpoint | None = None
    expires_at: datetime
    started: datetime
    accepted: datetime | None = None
    caller_video: bool = False
    requested_media: Media = "audio"
    video_enabled: bool = False
    answered_media: Media = "audio"

    def side(self, account: UUID) -> Side:
        if account == self.caller.account:
            return "caller"
        if account == self.recipient:
            return "callee"
        raise AppError("call_gone", 409)

    def selected(self, endpoint: Endpoint) -> bool:
        return endpoint == self.caller or endpoint == self.callee

    def answered(
        self, endpoint: Endpoint, now: datetime, callee_video: bool, answer_video: bool
    ) -> "Room":
        if self.recipient != endpoint.account:
            raise AppError("call_unavailable", 403)
        if self.callee:
            if self.callee != endpoint:
                raise AppError("call_gone", 409)
            return self
        enabled = self.caller_video and callee_video
        with_video = enabled and answer_video and self.requested_media == "video"
        return replace(
            self,
            callee=endpoint,
            accepted=now,
            expires_at=now + timedelta(seconds=LEASE),
            video_enabled=enabled,
            answered_media="video" if with_video else "audio",
        )


@dataclass(frozen=True)
class Actor:
    account: UUID
    session: UUID
    web: bool
    limited: bool = False

    def endpoint(self, eid: UUID) -> Endpoint:
        return Endpoint.bind(self.account, self.session, self.web, eid)


@dataclass(frozen=True)
class Participants:
    recipient: UUID
    caller_name: str
    recipient_name: str
    muted: bool

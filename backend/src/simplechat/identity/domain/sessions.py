from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Literal
from uuid import UUID

Client = Literal["web", "ios"]
ACCESS_TTL = timedelta(minutes=30)
INACTIVITY = timedelta(days=90)
NEW_SESSION_RESTRICTION = timedelta(hours=24)
RETRY_TTL = timedelta(seconds=30)
TICKET_TTL = timedelta(seconds=30)


class Rotation(StrEnum):
    ISSUE = "issue"
    RETRY = "retry"
    STALE = "stale"
    REVOKE = "revoke"


@dataclass(frozen=True, slots=True)
class DeviceInfo:
    """Display hints only. These values never establish device trust."""

    device_name: str
    os: str | None
    version: str | None
    ip: str | None
    region: str | None = None


@dataclass(frozen=True, slots=True)
class Session:
    session_id: UUID
    account_id: UUID
    client: Client
    generation: int
    last_user_activity_at: datetime
    access_expires_at: datetime
    revoked_at: datetime | None
    created_at: datetime
    device: DeviceInfo = DeviceInfo("Unknown", None, None, None)
    restricted_until: datetime | None = None

    def restricted(self, now: datetime) -> bool:
        return self.restricted_until is not None and now < self.restricted_until

    def live(self, now: datetime) -> bool:
        return self.revoked_at is None and now < self.last_user_activity_at + INACTIVITY

    def active(self, now: datetime) -> bool:
        return self.live(now) and now < self.access_expires_at


@dataclass(frozen=True, slots=True)
class PriorOperation:
    request_id: UUID
    valid_until: datetime
    ciphertext: bytes


def rotation_policy(
    current_generation: int,
    presented_generation: int,
    previous: PriorOperation | None,
    request_id: UUID,
    now: datetime,
) -> Rotation:
    same_request = previous is not None and previous.request_id == request_id
    if same_request and previous is not None and now < previous.valid_until:
        if presented_generation in (current_generation - 1, current_generation):
            return Rotation.RETRY
    if presented_generation != current_generation:
        return Rotation.REVOKE
    if same_request:
        return Rotation.STALE
    return Rotation.ISSUE

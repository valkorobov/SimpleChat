from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from simplechat.identity.domain.sessions import DeviceInfo

RETENTION = timedelta(days=90)
FAILURE_WINDOW = timedelta(minutes=10)
FAILURE_THRESHOLD = 5
SecurityKind = Literal[
    "approval_requested",
    "approval_granted",
    "approval_rejected",
    "emergency",
    "emergency_completed",
    "suspicious",
    "approval_changed",
    "factors_changed",
    "recovery_changed",
    "recovery_started",
    "recovery_waiting",
    "recovery_cancelled",
    "recovery_completed",
    "recovery_invite",
    "registration",
    "login",
    "login_failed",
    "logout",
    "session_revoked",
    "refresh_reuse",
]


@dataclass(frozen=True, slots=True)
class SecurityEvent:
    id: int
    kind: SecurityKind
    created_at: datetime
    session_id: UUID | None
    device: DeviceInfo
    count: int
    important: bool


def is_important(kind: str, count: int, threshold: int = FAILURE_THRESHOLD) -> bool:
    return (
        kind.startswith(("recovery_", "approval_"))
        or kind in {"emergency", "emergency_completed", "suspicious"}
        or kind in {"factors_changed", "login", "session_revoked", "refresh_reuse"}
        or (kind == "login_failed" and count >= threshold)
    )

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from simplechat.identity.domain.sessions import DeviceInfo

RETENTION = timedelta(days=90)
FAILURE_WINDOW = timedelta(minutes=10)
FAILURE_THRESHOLD = 3
SecurityKind = Literal[
    "registration", "login", "login_failed", "logout", "session_revoked", "refresh_reuse"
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


def is_important(kind: str, count: int) -> bool:
    return kind in {"login", "session_revoked", "refresh_reuse"} or (
        kind == "login_failed" and count >= FAILURE_THRESHOLD
    )

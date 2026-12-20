from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from simplechat.identity.domain.security import SecurityEvent, SecurityKind
from simplechat.identity.domain.sessions import Session


@dataclass(frozen=True, slots=True)
class SecurityPreview:
    id: int
    kind: SecurityKind
    created_at: datetime
    count: int
    unread_count: int


class SecurityPreviewLookup(Protocol):
    """Reads a separate Identity snapshot. No session or device data crosses this port."""

    async def preview(self, account_id: UUID) -> SecurityPreview | None: ...


@dataclass(frozen=True, slots=True)
class SecurityPage:
    items: list[SecurityEvent]
    next_before: int | None
    unread_count: int
    last_read_id: int


class SecurityActions(Protocol):
    async def events(
        self, session: Session, important: bool, before: int | None, limit: int
    ) -> SecurityPage: ...
    async def detail(self, session: Session, event_id: int) -> SecurityEvent: ...
    async def mark_read(self, session: Session, event_id: int) -> None: ...

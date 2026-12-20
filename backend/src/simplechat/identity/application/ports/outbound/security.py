from datetime import datetime
from typing import Protocol
from uuid import UUID

from simplechat.identity.application.ports.inbound.security import SecurityPreview
from simplechat.identity.domain.security import SecurityEvent
from simplechat.identity.domain.sessions import DeviceInfo


class SecurityRecorder(Protocol):
    async def record(
        self,
        account_id: UUID,
        kind: str,
        now: datetime,
        session_id: UUID | None,
        device: DeviceInfo,
    ) -> None: ...


class PersonalChanges(Protocol):
    async def user_changed(self, account_id: UUID) -> None: ...


class SecurityStore(Protocol):
    async def preview(self, account_id: UUID, cutoff: datetime) -> SecurityPreview | None: ...
    async def append(
        self,
        account_id: UUID,
        kind: str,
        now: datetime,
        session_id: UUID | None,
        device: DeviceInfo,
    ) -> None: ...
    async def page(
        self, account_id: UUID, cutoff: datetime, important: bool, before: int | None, limit: int
    ) -> list[SecurityEvent]: ...
    async def read_position(self, account_id: UUID, cutoff: datetime) -> tuple[int, int]: ...
    async def get(
        self, account_id: UUID, cutoff: datetime, event_id: int
    ) -> SecurityEvent | None: ...
    async def advance(self, account_id: UUID, event_id: int) -> bool: ...

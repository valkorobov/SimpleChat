from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol
from uuid import UUID

from simplechat.identity.domain.sessions import Client, DeviceInfo, Session


@dataclass(frozen=True, slots=True)
class Pair:
    session_id: UUID
    account_id: UUID
    access_expires_at: datetime
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class SessionDevice:
    session_id: UUID
    client: Client
    device_name: str
    os: str | None
    version: str | None
    created_at: datetime
    last_user_activity_at: datetime
    ip: str | None
    region: str | None
    restricted_until: datetime | None
    is_current: bool


@dataclass(frozen=True, slots=True)
class SessionList:
    items: list[SessionDevice]
    server_time: datetime


class Sessions(Protocol):
    async def create(
        self,
        account_id: UUID,
        client: Client,
        *,
        device: DeviceInfo | None = None,
        registration: bool = False,
    ) -> Pair: ...
    async def resolve(
        self,
        access_token: str,
        client: Client,
        *,
        activity: bool = False,
        expected_id: UUID | None = None,
        ip: str | None = None,
    ) -> Session: ...
    async def refresh(
        self,
        refresh_token: str,
        client: Client,
        request_id: UUID,
        *,
        expected_id: UUID | None = None,
        ip: str | None = None,
    ) -> Pair: ...
    async def devices(self, session: Session) -> SessionList: ...
    async def revoke(
        self, session: Session, target_id: UUID | None, *, ip: str | None = None
    ) -> None: ...
    async def ticket(self, session: Session) -> str: ...
    async def consume(self, ticket: str, client: Client) -> Session: ...
    async def active_batch(self, ids: set[UUID]) -> set[tuple[UUID, UUID, int]]: ...
    async def active(self, account_id: UUID, session_id: UUID, generation: int) -> bool: ...

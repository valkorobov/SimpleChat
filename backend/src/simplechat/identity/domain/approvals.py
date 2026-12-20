from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from simplechat.identity.domain.sessions import Client, DeviceInfo


@dataclass(frozen=True, slots=True)
class Approval:
    request_id: UUID
    phrase: str
    created_at: datetime
    expires_at: datetime
    device_name: str
    client: Client
    session_id: UUID | None


@dataclass(frozen=True, slots=True)
class Pending:
    request_id: UUID
    secret: str = field(repr=False)
    phrase: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class Review:
    id: UUID
    done: list[int]


@dataclass(frozen=True, slots=True)
class Queue:
    required: bool
    requests: list[Approval]


@dataclass(frozen=True, slots=True)
class Entry:
    request: Approval
    account_id: UUID
    version: int
    digest: bytes = field(repr=False)
    device: DeviceInfo
    granted: bool = False

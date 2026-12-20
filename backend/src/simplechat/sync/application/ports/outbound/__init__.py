from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from simplechat.sync.domain import Change


@dataclass(frozen=True, slots=True)
class Grant:
    account_id: UUID
    session_id: UUID
    generation: int


class SocketAccess(Protocol):
    async def consume(self, ticket: str, web: bool) -> Grant: ...

    async def active(self, grant: Grant) -> bool: ...

    async def member(self, grant: Grant, chat_id: UUID) -> bool: ...


class ResyncRequired(Exception):
    """The notification stream lost continuity. Reconnect and read a snapshot."""


class Changes(Protocol):
    async def get(self) -> Change: ...

    def delivery(self) -> AbstractContextManager[None]: ...


class SignalSource(Protocol):
    def subscribe(self, account_id: UUID) -> AbstractContextManager[Changes]: ...

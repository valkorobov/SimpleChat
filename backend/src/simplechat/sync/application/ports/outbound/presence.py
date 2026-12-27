from typing import Protocol
from uuid import UUID


class PresenceClient(Protocol):
    """Best-effort lease operations. Unavailable status never invalidates a socket."""

    async def connect(self, account: UUID, connection: UUID) -> bool: ...

    async def renew(self, connections: set[UUID]) -> set[UUID]: ...

    async def disconnect(self, connection: UUID, *, lost: bool) -> None: ...

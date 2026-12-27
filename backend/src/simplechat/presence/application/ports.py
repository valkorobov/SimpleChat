from datetime import datetime
from typing import Protocol
from uuid import UUID


class PresencePeers(Protocol):
    async def presence_peers(self, account_id: UUID) -> dict[UUID, UUID]:
        """Return authorized direct chat IDs mapped to the other account."""
        ...


class PresenceSignals(Protocol):
    async def presence_changed(self, account_ids: set[UUID]) -> None: ...


class PresenceStore(Protocol):
    async def snapshot(self, accounts: set[UUID], cutoff: datetime) -> dict[UUID, datetime | None]:
        """Online accounts map to None. Unknown accounts are omitted."""
        ...

    async def connect(
        self, account: UUID, connection: UUID, now: datetime, cutoff: datetime
    ) -> bool | None:
        """Return first-connection status, or None for a stale registration."""
        ...

    async def renew_many(
        self, connections: set[UUID], now: datetime, cutoff: datetime
    ) -> set[UUID]:
        """Return only the connection IDs that were still valid at the cutoff."""
        ...

    async def disconnect(
        self, connection: UUID, now: datetime | None, cutoff: datetime
    ) -> UUID | None:
        """Return the account only when the last connection has closed."""
        ...

    async def expire(self, cutoff: datetime) -> UUID | None: ...

"""Local lookups and resumable reconciliation with Identity."""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

PAGE_SIZE = 250


@dataclass(frozen=True, slots=True)
class Entry:
    account_id: UUID
    username: str
    display_name: str
    profile_version: int


class Source(Protocol):
    async def lookup(self, key: UUID | str) -> Entry: ...

    async def page(self, after: UUID | None) -> list[Entry]: ...


class Projection(Protocol):
    async def merge(self, entries: list[Entry]) -> None: ...

    async def page(self, after: UUID | None) -> list[Entry]: ...


@dataclass(slots=True)
class Directory:
    source: Source
    projection: Projection

    async def lookup(self, key: UUID | str) -> Entry:
        # A stale hit could point at a previous owner. The other public read
        # is /me, which must immediately reflect writes made through Identity.
        return await self.source.lookup(key)

    async def reconcile(self) -> None:
        # Each page commits independently. Resuming at the beginning is safe even
        # when Kafka delivered a newer version while the page was in flight.
        after = None
        while entries := await self.source.page(after):
            await self.projection.merge(entries)
            after = entries[-1].account_id

        # Re-read both directories, including the final empty page. New accounts
        # appearing during verification may require another pass.
        after = None
        while True:
            expected = await self.source.page(after)
            if expected != await self.projection.page(after):
                raise ValueError("Public profile directories diverged")
            if not expected:
                return
            after = expected[-1].account_id

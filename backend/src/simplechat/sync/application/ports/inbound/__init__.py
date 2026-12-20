from dataclasses import dataclass
from typing import Protocol
from uuid import UUID


@dataclass(frozen=True, slots=True)
class JournalEvent:
    seq: int
    kind: str
    entity_id: UUID


@dataclass(frozen=True, slots=True)
class JournalPage:
    floor: int
    events: tuple[JournalEvent, ...]


class ChangeJournal(Protocol):
    async def append(self, chat_id: UUID, seq: int, kind: str, entity_id: UUID) -> None: ...

    async def user_changed(self, account_id: UUID) -> None: ...

    async def users_changed(self, account_ids: set[UUID]) -> None: ...

    async def page(self, chat_id: UUID, after: int, limit: int) -> JournalPage: ...

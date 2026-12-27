from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID


@dataclass(frozen=True, slots=True)
class Count:
    chat_id: UUID
    membership_id: UUID
    last_event_seq: int
    last_read_seq: int
    unread_count: int

    @property
    def version(self) -> tuple[UUID, int, int]:
        return self.chat_id, self.last_event_seq, self.last_read_seq


type Counts = Mapping[UUID, Count]


class Cache(Protocol):
    async def read(self, account_id: UUID) -> Counts: ...

    async def update(self, account_id: UUID, previous: Counts, current: Counts) -> None: ...


class InvalidSnapshot(ValueError):
    """Retry a full read before reporting any loss of access to the client."""


def resolve_counts(
    account_id: UUID,
    previous: Counts,
    *,
    owner: UUID,
    total: int,
    rows: Sequence[Count],
    reuse: Sequence[UUID],
) -> dict[UUID, Count]:
    if account_id != owner or total != len(rows):
        raise InvalidSnapshot
    if len({row.chat_id for row in rows}) != total:
        raise InvalidSnapshot
    by_membership = {row.membership_id: row for row in rows}
    if len(by_membership) != total or len(set(reuse)) != len(reuse):
        raise InvalidSnapshot
    expected = set()
    for row in rows:
        if not (0 <= row.last_read_seq <= row.last_event_seq):
            raise InvalidSnapshot
        if not 0 <= row.unread_count <= row.last_event_seq - row.last_read_seq:
            raise InvalidSnapshot
        cached = previous.get(row.membership_id)
        if cached and cached.version == row.version:
            expected.add(row.membership_id)
    if expected != set(reuse):
        raise InvalidSnapshot
    for mid in reuse:
        cached, item = previous[mid], by_membership[mid]
        if (
            cached.membership_id != mid
            or item.unread_count
            or not 0 <= cached.unread_count <= item.last_event_seq - item.last_read_seq
        ):
            raise InvalidSnapshot
        by_membership[mid] = cached
    return by_membership

"""Rebuild Inbox rows solely from a confirmed Chat snapshot and its request."""

from collections import OrderedDict
from dataclasses import dataclass
from time import monotonic
from uuid import UUID

from pydantic import TypeAdapter

from simplechat.conversations.application.ports.inbound import (
    ChatItem,
    ChatSnapshotV2,
    LastMessage,
    chat_item,
)
from simplechat.inbox.application import Count, Counts, InvalidSnapshot, resolve_counts

type Key = tuple[UUID, UUID]  # account and membership, scoped to this v2-only cache


@dataclass(frozen=True, slots=True)
class _Preview:
    key: Key
    version: tuple[UUID, int, int]  # chat, event and read positions
    message: LastMessage | None
    expires: float
    size: int


type Previews = dict[UUID, _Preview]


class PreviewCache:
    """Bounded, process-local LRU. A hit is an offer to Chat, never a grant."""

    def __init__(
        self, *, capacity: int = 4096, max_bytes: int = 4 * 1024 * 1024, ttl: float = 120
    ) -> None:
        self.capacity = capacity
        self.max_bytes = max_bytes
        self.ttl = ttl
        self._message = TypeAdapter(LastMessage)
        self._rows: OrderedDict[Key, _Preview] = OrderedDict()
        self._bytes = 0

    def capture(self, account_id: UUID, known: Counts) -> Previews:
        # Pin the exact values offered, even if another request evicts or
        # replaces them while Chat is taking its snapshot.
        now = monotonic()
        result = {}
        for mid, count in known.items():
            row = self._rows.get((account_id, mid))
            if row is None:
                continue
            if row.expires <= now:
                self._remove(row)
            elif row.version == count.version:
                self._rows.move_to_end(row.key)
                result[mid] = row
        return result

    def _remove(self, row: _Preview) -> None:
        del self._rows[row.key]
        self._bytes -= row.size

    def discard(self, account_id: UUID, previous: Counts) -> None:
        for mid, count in previous.items():
            row = self._rows.get((account_id, mid))
            if row is not None and row.version == count.version:
                self._remove(row)

    def prune(self) -> None:
        now = monotonic()
        for row in list(self._rows.values()):
            if row.expires <= now:
                self._remove(row)

    def update(
        self, account_id: UUID, previous: Counts, current: Counts, fresh: list[ChatItem]
    ) -> None:
        self.discard(account_id, {mid: previous[mid] for mid in previous.keys() - current.keys()})
        expires = monotonic() + self.ttl
        for item in fresh:
            mid = item.membership_id
            key = (account_id, mid)
            old = self._rows.get(key)
            version = current[mid].version
            if old is not None:
                # A late response cannot replace a newer snapshot or renew its TTL.
                chat, event, read = old.version
                if chat != item.chat_id or event > item.last_event_seq or read > item.last_read_seq:
                    continue
                if old.version == version:
                    continue
                self._remove(old)
            message = item.last_message
            size = len(self._message.dump_json(message)) if message is not None else len(b"null")
            if size > self.max_bytes:
                continue
            self._rows[key] = _Preview(key, version, message, expires, size)
            self._bytes += size
            while len(self._rows) > self.capacity or self._bytes > self.max_bytes:
                self._bytes -= self._rows.popitem(last=False)[1].size


def validate_card(item: ChatItem) -> None:
    """Reject incomplete cards before either cache is updated or the list is sorted."""
    message = item.last_message
    if item.created_at.tzinfo is None or (item.pinned_at and item.pinned_at.tzinfo is None):
        raise InvalidSnapshot
    if message is None:
        # A direct or saved chat starts with a message. Deletion leaves a tombstone.
        # Group membership events can precede the very first message.
        if (item.peer or item.saved) and item.last_event_seq:
            raise InvalidSnapshot
    elif (
        message.created_at.tzinfo is None
        or not 0 < message.created_seq <= item.last_event_seq
        or (message.deleted_at and (message.deleted_at.tzinfo is None or message.text))
    ):
        raise InvalidSnapshot


def resolve_snapshot(
    account_id: UUID,
    previous: Counts,
    page: ChatSnapshotV2,
    previews: Previews,
    cache: PreviewCache | None,
) -> tuple[list[ChatItem], Counts]:
    if page.version != 2:
        raise InvalidSnapshot
    counts = resolve_counts(
        account_id,
        previous,
        owner=page.account_id,
        total=page.total,
        rows=[
            Count(
                row.entry.chat_id,
                row.entry.membership_id,
                row.entry.last_event_seq,
                row.entry.last_read_seq,
                row.unread_count or 0,
            )
            for row in page.items
        ],
        reuse=[row.entry.membership_id for row in page.items if row.unread_count is None],
    )
    items = []
    fresh = []
    for row in page.items:
        entry = row.entry
        mid = entry.membership_id
        count = counts[mid]
        if entry.peer_id != (row.peer.account_id if row.peer else None):
            raise InvalidSnapshot
        if entry.saved and (row.peer or count.unread_count or entry.read_receipts):
            raise InvalidSnapshot
        for span in entry.read_receipts:
            if not 0 <= span.after_seq < span.through_seq <= entry.last_event_seq:
                raise InvalidSnapshot
        # A group needs a freshly resolved author even on an unread-count hit.
        eligible = row.peer is not None or entry.saved
        known = previews.get(mid) if eligible and row.unread_count is None else None
        if row.last_message == "reuse":
            if known is None or known.key != (account_id, mid) or known.version != count.version:
                raise InvalidSnapshot
            message = known.message
        else:
            if known is not None:
                raise InvalidSnapshot
            message = row.last_message
            if (
                message
                and message.author
                and (eligible or message.author.account_id != message.sender_id)
            ):
                raise InvalidSnapshot
            if message is None and count.unread_count:
                raise InvalidSnapshot
        if eligible and message and message.sender_id not in (account_id, entry.peer_id):
            raise InvalidSnapshot
        item = chat_item(entry, row.peer, row.avatar_id, message, count.unread_count)
        validate_card(item)
        items.append(item)
        if cache is not None and eligible and known is None:
            fresh.append(item)
    if cache is not None:
        cache.update(account_id, previous, counts, fresh)
    return items, counts

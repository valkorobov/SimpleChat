from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import delete, func, select, text, true
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from simplechat.sync.application.ports.inbound import JournalEvent, JournalPage
from simplechat.sync.domain import Change, ChatChange, PresenceChange, UserChange
from simplechat.sync.infrastructure.notifications import CHANNEL, encode
from simplechat.sync.infrastructure.persistence.models import ChatEventFloorRow, ChatEventRow

RETENTION = timedelta(days=30)
MAX_BATCH = 512


class PostgresChangeJournal:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def _require_transaction(self) -> None:
        if not self._session.in_transaction():
            raise RuntimeError("The calling use case must open a transaction")

    async def append(self, chat_id: UUID, seq: int, kind: str, entity_id: UUID) -> None:
        self._require_transaction()
        change = ChatChange(chat_id, seq)
        self._session.add(ChatEventRow(chat_id=chat_id, seq=seq, kind=kind, entity_id=entity_id))
        await self._session.flush()
        await self._notify(change)

    async def user_changed(self, account_id: UUID) -> None:
        self._require_transaction()
        await self._notify(UserChange(account_id))

    async def users_changed(self, account_ids: set[UUID]) -> None:
        await self._batch([encode(UserChange(uid)) for uid in account_ids])

    async def presence_changed(self, account_ids: set[UUID]) -> None:
        await self._batch([encode(PresenceChange(uid)) for uid in account_ids])

    async def _batch(self, payloads: list[str]) -> None:
        self._require_transaction()
        if not payloads:
            return
        # Send ordinary per-user invalidations in a single transaction round trip.
        await self._session.execute(
            text(
                "SELECT pg_notify(:channel, payload) FROM unnest(CAST(:batch AS text[])) AS t(payload)"
            ),
            {"channel": CHANNEL, "batch": payloads},
        )

    async def page(self, chat_id: UUID, after: int, limit: int) -> JournalPage:
        self._require_transaction()
        # A single statement keeps the floor and rows consistent even under READ COMMITTED.
        marker = (
            select(ChatEventFloorRow.floor)
            .where(ChatEventFloorRow.chat_id == chat_id)
            .scalar_subquery()
        )
        cursor = select(func.coalesce(marker, 0).label("floor")).subquery()
        events = (
            select(ChatEventRow.seq, ChatEventRow.kind, ChatEventRow.entity_id)
            .where(ChatEventRow.chat_id == chat_id, ChatEventRow.seq > after)
            .order_by(ChatEventRow.seq)
            .limit(limit)
            .subquery()
        )
        query = (
            select(cursor.c.floor, events)
            .select_from(cursor.outerjoin(events, true()))
            .order_by(events.c.seq)
        )
        rows = (await self._session.execute(query)).all()
        return JournalPage(
            floor=rows[0].floor,
            events=tuple(
                JournalEvent(row.seq, row.kind, row.entity_id)
                for row in rows
                if row.seq is not None
            ),
        )

    async def cleanup(self, now: datetime, *, batch_size: int = MAX_BATCH) -> int:
        """Claim one chat's oldest retained event and prune a bounded, contiguous prefix."""
        self._require_transaction()
        if not 1 <= batch_size <= MAX_BATCH:
            raise ValueError("Invalid journal cleanup batch size")
        cutoff = now - RETENTION
        # Lock only the first retained event of each eligible chat. Other workers skip
        # this chat, even before its first floor row has been created.
        head = (
            select(ChatEventRow.chat_id, ChatEventRow.seq)
            .outerjoin(ChatEventFloorRow, ChatEventFloorRow.chat_id == ChatEventRow.chat_id)
            .where(
                ChatEventRow.created_at <= cutoff,
                ChatEventRow.seq - 1 == func.coalesce(ChatEventFloorRow.floor, 0),
            )
            .order_by(ChatEventRow.created_at, ChatEventRow.chat_id, ChatEventRow.seq)
            .limit(1)
            .with_for_update(of=ChatEventRow, skip_locked=True)
        )
        first = (await self._session.execute(head)).one_or_none()
        if first is None:
            return 0
        chat_id, first_seq = first._tuple()

        # Transaction timestamps can be out of order. Never cross a fresh, missing
        # or locked event, even when subsequent events would be old enough.
        candidates = (
            select(ChatEventRow.seq, ChatEventRow.created_at)
            .where(ChatEventRow.chat_id == chat_id, ChatEventRow.seq >= first_seq)
            .order_by(ChatEventRow.seq)
            .limit(batch_size)
            .with_for_update(skip_locked=True)
        )
        last = first_seq - 1
        for row in await self._session.execute(candidates):
            if row.seq != last + 1 or row.created_at > cutoff:
                break
            last = row.seq
        if last < first_seq:
            return 0

        await self._session.execute(
            delete(ChatEventRow).where(
                ChatEventRow.chat_id == chat_id, ChatEventRow.seq.between(first_seq, last)
            )
        )
        await self._session.execute(
            insert(ChatEventFloorRow)
            .values(chat_id=chat_id, floor=last)
            .on_conflict_do_update(index_elements=[ChatEventFloorRow.chat_id], set_={"floor": last})
        )
        return last - first_seq + 1

    async def _notify(self, change: Change) -> None:
        # PostgreSQL delivers this signal only if the caller commits the same transaction.
        await self._session.execute(
            text("SELECT pg_notify(:channel, :payload)"),
            {"channel": CHANNEL, "payload": encode(change)},
        )

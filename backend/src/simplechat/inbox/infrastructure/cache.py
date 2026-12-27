from datetime import datetime
from itertools import batched
from uuid import UUID

from sqlalchemy import BigInteger, CheckConstraint, DateTime, delete, func, select, text, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from simplechat.inbox.application import Count, Counts
from simplechat.shared.database import Base

MAX_ROWS = 100_000
BATCH = 500


class CounterRow(Base):
    __tablename__ = "inbox_counts"
    __table_args__ = (
        CheckConstraint(
            "last_read_seq >= 0 AND last_event_seq >= last_read_seq "
            "AND unread_count BETWEEN 0 AND last_event_seq - last_read_seq",
            name="cursors",
        ),
    )
    account_id: Mapped[UUID] = mapped_column(primary_key=True)
    chat_id: Mapped[UUID] = mapped_column(primary_key=True)
    membership_id: Mapped[UUID] = mapped_column(primary_key=True)
    last_event_seq: Mapped[int] = mapped_column(BigInteger)
    last_read_seq: Mapped[int] = mapped_column(BigInteger)
    unread_count: Mapped[int] = mapped_column(BigInteger)
    cached_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), index=True, server_default=func.now()
    )


class SqlCache:
    def __init__(self, database: async_sessionmaker[AsyncSession]) -> None:
        self.database = database

    async def read(self, account_id: UUID) -> Counts:
        async with self.database() as session:
            rows = await session.execute(
                select(
                    CounterRow.chat_id,
                    CounterRow.membership_id,
                    CounterRow.last_event_seq,
                    CounterRow.last_read_seq,
                    CounterRow.unread_count,
                ).where(
                    CounterRow.account_id == account_id,
                    CounterRow.cached_at > func.now() - text("interval '1 day'"),
                )
            )
            return {r.membership_id: Count(*r._tuple()) for r in rows}

    async def update(self, account_id: UUID, previous: Counts, current: Counts) -> None:
        # Keep the read-only hot path free of writes and order competing upserts alike.
        changed = sorted(k for k, v in current.items() if previous.get(k) != v)
        removed = sorted(previous.keys() - current.keys())
        if not changed and not removed:
            return
        async with self.database.begin() as session:
            for batch in batched(changed, BATCH, strict=False):
                changes = insert(CounterRow).values(
                    [
                        dict(
                            account_id=account_id,
                            chat_id=current[mid].chat_id,
                            membership_id=mid,
                            last_event_seq=current[mid].last_event_seq,
                            last_read_seq=current[mid].last_read_seq,
                            unread_count=current[mid].unread_count,
                        )
                        for mid in batch
                    ]
                )
                new = changes.excluded
                await session.execute(
                    changes.on_conflict_do_update(
                        index_elements=["account_id", "chat_id", "membership_id"],
                        set_={
                            "last_event_seq": new.last_event_seq,
                            "last_read_seq": new.last_read_seq,
                            "unread_count": new.unread_count,
                            "cached_at": func.now(),
                        },
                        where=(new.last_event_seq >= CounterRow.last_event_seq)
                        & (new.last_read_seq >= CounterRow.last_read_seq),
                    )
                )
            # Never sweep entries added or advanced while Chat was answering.
            for batch in batched(removed, BATCH, strict=False):
                await session.execute(
                    delete(CounterRow).where(
                        CounterRow.account_id == account_id,
                        tuple_(
                            CounterRow.membership_id,
                            CounterRow.chat_id,
                            CounterRow.last_event_seq,
                            CounterRow.last_read_seq,
                        ).in_([(mid, *previous[mid].version) for mid in batch]),
                    )
                )

    async def prune(self) -> None:
        async with self.database.begin() as session:
            await session.execute(
                text("""
                DELETE FROM inbox_counts WHERE cached_at <= now() - interval '1 day'
            """)
            )
            await session.execute(
                text("""
                DELETE FROM inbox_counts WHERE ctid IN (
                    SELECT ctid FROM inbox_counts ORDER BY cached_at DESC OFFSET :limit
                )
            """),
                {"limit": MAX_ROWS},
            )

"""Journal pages and retention against an isolated, migrated PostgreSQL database."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from simplechat.conversations.infrastructure.persistence.models import ChatRow
from simplechat.identity.infrastructure.persistence.models import AccountRow
from simplechat.messaging.infrastructure.persistence.models import MessageRow
from simplechat.shared.database import SqlUnitOfWork
from simplechat.sync.application.ports.inbound import JournalEvent, JournalPage
from simplechat.sync.infrastructure.persistence.journal import PostgresChangeJournal
from simplechat.sync.infrastructure.persistence.models import ChatEventRow

pytestmark = pytest.mark.integration
NOW = datetime(2026, 12, 13, tzinfo=UTC)
CUTOFF = NOW - timedelta(days=30)
OLD = CUTOFF - timedelta(days=1)


async def _seed(
    session: AsyncSession, times: dict[int, datetime]
) -> tuple[UUID, tuple[JournalEvent, ...]]:
    chat_id, sender = uuid4(), uuid4()
    await session.execute(
        insert(AccountRow).values(
            id=sender, login=sender.hex, password_hash="unused", created_at=OLD
        )
    )
    await session.execute(
        insert(ChatRow).values(id=chat_id, kind="direct", created_at=OLD, last_event_seq=max(times))
    )
    events = tuple(JournalEvent(seq, "message.created", uuid4()) for seq in sorted(times))
    for event in reversed(events):
        await session.execute(
            insert(MessageRow).values(
                id=event.entity_id,
                sender_id=sender,
                chat_id=chat_id,
                client_message_id=uuid4(),
                submission_digest=bytes(32),
                kind="text",
                text=f"Message {event.seq}",
                created_seq=event.seq,
                updated_seq=event.seq,
                content_version=1,
                created_at=times[event.seq],
            )
        )
        await session.execute(
            insert(ChatEventRow).values(
                chat_id=chat_id,
                seq=event.seq,
                kind=event.kind,
                entity_id=event.entity_id,
                created_at=times[event.seq],
            )
        )
    return chat_id, events


async def test_retention_stops_at_fresh_event_and_preserves_chat_history(
    engine: AsyncEngine,
) -> None:
    database = async_sessionmaker(engine)
    tick = timedelta(microseconds=1)
    async with database.begin() as session:
        chat_id, events = await _seed(session, {1: OLD, 2: CUTOFF, 3: CUTOFF + tick, 4: OLD})
    async with database.begin() as session:
        journal = PostgresChangeJournal(session)
        assert await journal.page(chat_id, 1, 2) == JournalPage(0, events[1:3])
        assert await journal.cleanup(NOW) == 2
        assert await journal.page(chat_id, 2, 100) == JournalPage(2, events[2:])
        assert await journal.cleanup(NOW) == 0
    async with database.begin() as session:
        journal = PostgresChangeJournal(session)
        assert await journal.cleanup(NOW + tick) == 2
        assert await journal.page(chat_id, 3, 100) == JournalPage(4, ())
        assert await journal.page(chat_id, 4, 100) == JournalPage(4, ())
        assert await journal.cleanup(NOW + tick) == 0
        query = select(ChatRow.last_event_seq).where(ChatRow.id == chat_id)
        assert await session.scalar(query) == 4
        messages = select(MessageRow.id).where(MessageRow.chat_id == chat_id)
        ids = await session.scalars(messages.order_by(MessageRow.created_seq))
        assert list(ids) == [event.entity_id for event in events]


async def test_gap_cannot_advance_floor_or_starve_other_chats(engine: AsyncEngine) -> None:
    database = async_sessionmaker(engine)
    async with database.begin() as session:
        first, events = await _seed(session, {1: OLD, 3: OLD})
        second, second_events = await _seed(session, {1: CUTOFF})
        journal = PostgresChangeJournal(session)
        assert await journal.cleanup(NOW) == 1
        assert await journal.page(first, 0, 100) == JournalPage(1, events[1:])
        assert await journal.page(second, 0, 100) == JournalPage(0, second_events)
        assert await journal.cleanup(NOW) == 1
        assert await journal.page(second, 0, 100) == JournalPage(1, ())
        assert await journal.cleanup(NOW) == 0


async def test_concurrent_workers_skip_locked_prefix_and_rollback_both_changes(
    engine: AsyncEngine,
) -> None:
    database = async_sessionmaker(engine)
    async with database.begin() as session:
        chat_id, events = await _seed(session, {1: OLD, 2: OLD, 3: OLD})

    async with database() as worker:
        await worker.begin()
        journal = PostgresChangeJournal(worker)
        assert await journal.cleanup(NOW, batch_size=2) == 2
        assert await journal.page(chat_id, 0, 100) == JournalPage(2, events[2:])
        async with asyncio.timeout(5), database.begin() as competing:
            other = PostgresChangeJournal(competing)
            assert await other.cleanup(NOW) == 0
            assert await other.page(chat_id, 0, 100) == JournalPage(0, events)
        await worker.rollback()

    async with database() as reader, SqlUnitOfWork(reader).transaction(snapshot=True):
        page = PostgresChangeJournal(reader).page
        assert await page(chat_id, 0, 100) == JournalPage(0, events)
        async with database.begin() as writer:
            assert await PostgresChangeJournal(writer).cleanup(NOW, batch_size=1) == 1
        assert await page(chat_id, 0, 100) == JournalPage(0, events)

    async with database.begin() as session:
        journal = PostgresChangeJournal(session)
        assert await journal.page(chat_id, 0, 100) == JournalPage(1, events[1:])
        assert await journal.cleanup(NOW) == 2
        assert await journal.page(chat_id, 0, 100) == JournalPage(3, ())

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, call, patch
from uuid import uuid4

import pytest
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from simplechat.bootstrap.maintenance import _purge_journal
from simplechat.sync.infrastructure.persistence.journal import MAX_BATCH, PostgresChangeJournal


async def test_journal_never_starts_its_own_transaction_or_unbounded_batch() -> None:
    async with AsyncSession() as session:
        journal = PostgresChangeJournal(session)
        now = datetime.now(UTC)
        with pytest.raises(RuntimeError, match="transaction"):
            await journal.page(uuid4(), 0, 10)
        with pytest.raises(RuntimeError, match="transaction"):
            await journal.cleanup(now)
        assert not session.in_transaction()
        async with session.begin():
            for size in (0, -1, MAX_BATCH + 1):
                with pytest.raises(ValueError, match="batch size"):
                    await journal.cleanup(now, batch_size=size)


async def test_journal_worker_releases_transaction_between_batches_and_retries() -> None:
    database = MagicMock()
    cleanup = AsyncMock(side_effect=[SQLAlchemyError(), 3, 0])
    sleep = AsyncMock(side_effect=[None, None, asyncio.CancelledError()])
    with (
        patch.object(PostgresChangeJournal, "cleanup", cleanup),
        patch("simplechat.bootstrap.maintenance.asyncio.sleep", sleep),
        pytest.raises(asyncio.CancelledError),
    ):
        await _purge_journal(database)
    assert database.begin.call_count == 3
    assert database.begin.return_value.__aexit__.await_count == 3
    assert cleanup.await_count == 3
    assert sleep.await_args_list == [call(60), call(0.05), call(60)]

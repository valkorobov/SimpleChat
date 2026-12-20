"""Expire credentials and prune the change journal in independent transactions."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from simplechat.identity.infrastructure.persistence.security import SqlSecurityStore
from simplechat.identity.infrastructure.persistence.sessions import SqlSessionStore
from simplechat.shared.runtime import SystemClock
from simplechat.sync.infrastructure.persistence.journal import PostgresChangeJournal

logger = logging.getLogger(__name__)


async def _purge(database: async_sessionmaker[AsyncSession]) -> None:
    while True:
        try:
            async with database.begin() as session:
                await SqlSessionStore(session).cleanup(SystemClock().now())
        except (OSError, SQLAlchemyError, TimeoutError):
            logger.warning("Session cleanup unavailable, retrying on next interval")
        await asyncio.sleep(30)


async def _purge_journal(
    database: async_sessionmaker[AsyncSession],
    store: type[PostgresChangeJournal] | type[SqlSecurityStore] = PostgresChangeJournal,
) -> None:
    while True:
        removed = 0
        try:
            async with database.begin() as session:
                removed = await store(session).cleanup(SystemClock().now())
        except (OSError, SQLAlchemyError, TimeoutError):
            removed = 0
            logger.warning("%s cleanup unavailable, retrying on next interval", store.__name__)
        # Release all locks between batches. Back off when idle or the database is down.
        await asyncio.sleep(0.05 if removed else 60)


@asynccontextmanager
async def maintenance(database: async_sessionmaker[AsyncSession]) -> AsyncIterator[None]:
    async with asyncio.TaskGroup() as group:
        credentials = group.create_task(_purge(database), name="simplechat-session-cleanup")
        journal = group.create_task(_purge_journal(database), name="simplechat-journal-cleanup")
        security = group.create_task(
            _purge_journal(database, SqlSecurityStore), name="simplechat-security-cleanup"
        )
        try:
            yield
        finally:
            credentials.cancel()
            journal.cancel()
            security.cancel()

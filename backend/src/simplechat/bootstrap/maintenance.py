"""Expire credentials and prune the change journal in independent transactions."""

import asyncio
import logging
from datetime import timedelta

from sqlalchemy import delete, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from simplechat.conversations.infrastructure.persistence.models import ChatRow
from simplechat.identity.infrastructure.persistence.approvals import ApprovalRow, ProtectionRow
from simplechat.identity.infrastructure.persistence.factors import ChallengeRow
from simplechat.identity.infrastructure.persistence.recovery import SqlRecoveryStore
from simplechat.identity.infrastructure.persistence.security import SqlSecurityStore
from simplechat.identity.infrastructure.persistence.sessions import SqlSessionStore
from simplechat.media.infrastructure.persistence.models import AssetRow
from simplechat.messaging.infrastructure.persistence.models import MessageRow
from simplechat.shared.runtime import SystemClock
from simplechat.sync.application.ports.outbound import ResyncRequired
from simplechat.sync.application.use_cases.presence import PresenceScope
from simplechat.sync.infrastructure.persistence.journal import PostgresChangeJournal
from simplechat.sync.infrastructure.persistence.models import ChatEventRow

logger = logging.getLogger(__name__)


async def purge_closed_group(session: AsyncSession) -> bool:
    """Remove at most one closed group and its contents in one transaction."""
    chat = await session.scalar(
        select(ChatRow.id)
        .where(ChatRow.kind == "group", ChatRow.closed_at.is_not(None))
        .order_by(ChatRow.closed_at)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if chat is None:
        return False
    await session.execute(
        update(AssetRow)
        .where(AssetRow.chat_id == chat)
        .values(status="expired", available_at=SystemClock().now())
    )
    await session.execute(delete(MessageRow).where(MessageRow.chat_id == chat))
    await session.execute(delete(ChatEventRow).where(ChatEventRow.chat_id == chat))
    await session.execute(delete(ChatRow).where(ChatRow.id == chat))
    return True


async def _purge(database: async_sessionmaker[AsyncSession], service: str) -> None:
    while True:
        try:
            if service == "identity":
                async with database.begin() as session:
                    await SqlSessionStore(session).cleanup(SystemClock().now())
                    await SqlRecoveryStore(session).cleanup(SystemClock().now())
                    now = SystemClock().now()
                    await session.execute(delete(ApprovalRow).where(ApprovalRow.expires_at <= now))
                    await session.execute(
                        delete(ProtectionRow).where(
                            ProtectionRow.created_at <= now - timedelta(days=90)
                        )
                    )
                    await session.execute(
                        delete(ChallengeRow).where(ChallengeRow.expires_at <= SystemClock().now())
                    )
            if service == "chat":
                async with database.begin() as session:
                    if await purge_closed_group(session):
                        continue
        except (OSError, SQLAlchemyError, TimeoutError):
            logger.warning("Session or group cleanup unavailable, retrying on next interval")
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


async def _expire_presence(scope: PresenceScope) -> None:
    while True:
        try:
            async with scope() as service:
                if await service.expire():
                    continue
        except ResyncRequired:
            logger.warning("Presence cleanup unavailable, retrying on next interval")
        await asyncio.sleep(5)

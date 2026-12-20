from dataclasses import dataclass
from datetime import datetime
from itertools import batched
from uuid import UUID

from sqlalchemy import delete, exists, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from simplechat.sync.infrastructure.persistence.models import ConnectionRow, PresenceRow


@dataclass(slots=True)
class SqlPresence:
    session: AsyncSession

    async def snapshot(self, accounts: set[UUID], cutoff: datetime) -> dict[UUID, datetime | None]:
        query = (
            select(
                PresenceRow.account_id, PresenceRow.last_seen_at, func.max(ConnectionRow.seen_at)
            )
            .outerjoin(ConnectionRow)
            .group_by(PresenceRow.account_id)
        )
        result: dict[UUID, datetime | None] = {}
        for batch in batched(accounts, 500, strict=False):
            rows = await self.session.execute(query.where(PresenceRow.account_id.in_(batch)))
            for account, last, pulse in rows:
                result[account] = None if pulse and pulse > cutoff else max(last, pulse or last)
        return result

    async def _lock(self, account: UUID) -> None:
        # Serialize first/last transitions across API workers. A tab has its own
        # connection even when its cookies and session are shared with other tabs.
        await self.session.execute(
            select(PresenceRow.account_id)
            .where(PresenceRow.account_id == account)
            .with_for_update()
        )

    async def _online(self, account: UUID, cutoff: datetime) -> bool:
        return bool(
            await self.session.scalar(
                select(
                    exists().where(
                        ConnectionRow.account_id == account, ConnectionRow.seen_at > cutoff
                    )
                )
            )
        )

    async def connect(
        self, account: UUID, connection: UUID, now: datetime, cutoff: datetime
    ) -> bool:
        # The upsert takes the same per-account lock as disconnect. Keep a
        # confirmed visit even in a backup that omits all live connections.
        await self.session.execute(
            insert(PresenceRow)
            .values(account_id=account, last_seen_at=now)
            .on_conflict_do_update(
                index_elements=[PresenceRow.account_id],
                set_={"last_seen_at": func.greatest(PresenceRow.last_seen_at, now)},
            )
        )
        first = not await self._online(account, cutoff)
        self.session.add(ConnectionRow(id=connection, account_id=account, seen_at=now))
        return first

    async def renew_many(
        self, connections: set[UUID], now: datetime, cutoff: datetime
    ) -> set[UUID]:
        # A late pong must not resurrect an expired connection.
        renewed: set[UUID] = set()
        for batch in batched(connections, 500, strict=False):
            renewed.update(
                await self.session.scalars(
                    update(ConnectionRow)
                    .where(ConnectionRow.id.in_(batch), ConnectionRow.seen_at > cutoff)
                    .values(seen_at=now)
                    .returning(ConnectionRow.id)
                )
            )
        return renewed

    async def _record_exit(self, account: UUID, last: datetime, cutoff: datetime) -> bool:
        await self.session.execute(
            update(PresenceRow)
            .where(PresenceRow.account_id == account)
            .values(last_seen_at=func.greatest(PresenceRow.last_seen_at, last))
        )
        return not await self._online(account, cutoff)

    async def disconnect(
        self, account: UUID, connection: UUID, now: datetime | None, cutoff: datetime
    ) -> bool:
        await self._lock(account)
        seen = await self.session.scalar(
            delete(ConnectionRow)
            .where(ConnectionRow.account_id == account, ConnectionRow.id == connection)
            .returning(ConnectionRow.seen_at)
        )
        if seen is None:
            return False
        last = now if now is not None and seen > cutoff else seen
        return await self._record_exit(account, last, cutoff)

    async def expire(self, cutoff: datetime) -> tuple[UUID, bool] | None:
        # A process killed without a close frame leaves short-lived rows. A
        # snapshot ignores them even before this periodic cleanup gets a turn.
        stale = select(ConnectionRow.account_id).where(ConnectionRow.seen_at <= cutoff)
        account = await self.session.scalar(
            select(PresenceRow.account_id)
            .where(PresenceRow.account_id.in_(stale))
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if account is None:
            return None
        removed = await self.session.scalars(
            delete(ConnectionRow)
            .where(ConnectionRow.account_id == account, ConnectionRow.seen_at <= cutoff)
            .returning(ConnectionRow.seen_at)
        )
        last = max(removed, default=None)
        return account, last is not None and await self._record_exit(account, last, cutoff)

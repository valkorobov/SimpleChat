"""One owner-scoped journal, with a filtered read-only projection for system alerts."""

from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ColumnElement,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    String,
    delete,
    func,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from simplechat.identity.application.ports.inbound.security import SecurityPreview
from simplechat.identity.domain.security import (
    FAILURE_THRESHOLD,
    FAILURE_WINDOW,
    RETENTION,
    SecurityEvent,
    SecurityKind,
    is_important,
)
from simplechat.identity.domain.sessions import DeviceInfo
from simplechat.shared.database import Base


class SecurityPreferencesRow(Base):
    __tablename__ = "security_preferences"

    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    last_read_id: Mapped[int] = mapped_column(BigInteger, server_default="0")


class SecurityEventRow(Base):
    __tablename__ = "security_events"
    __table_args__ = (
        CheckConstraint("count > 0", name="positive_count"),
        Index(None, "account_id", "id"),
        Index(None, "created_at", "id"),
        Index(None, "account_id", "kind", "ip", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(maxvalue=2**53 - 1), primary_key=True)
    account_id: Mapped[UUID] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"))
    kind: Mapped[SecurityKind] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    session_id: Mapped[UUID | None]
    device_name: Mapped[str]
    os: Mapped[str | None]
    version: Mapped[str | None]
    ip: Mapped[str | None]
    region: Mapped[str | None]
    count: Mapped[int]
    important: Mapped[bool]
    superseded: Mapped[bool] = mapped_column(server_default="false")

    def domain(self) -> SecurityEvent:
        return SecurityEvent(
            self.id,
            self.kind,
            self.created_at,
            self.session_id,
            DeviceInfo(self.device_name, self.os, self.version, self.ip, self.region),
            self.count,
            self.important,
        )


class SqlSecurityStore:
    def __init__(
        self, db: AsyncSession, failed_logins: int = FAILURE_THRESHOLD, activity_limit: int = 3
    ) -> None:
        self.failed_logins = failed_logins
        self.activity_limit = activity_limit
        self.db = db

    async def append(
        self,
        account_id: UUID,
        kind: str,
        now: datetime,
        session_id: UUID | None,
        device: DeviceInfo,
    ) -> None:
        if not self.db.in_transaction():
            raise RuntimeError("The calling use case must open a transaction")
        # Serialize *before* allocating an ID. A later commit must never hide
        # an earlier pending alert behind a read position on another device.
        await self.db.execute(
            insert(SecurityPreferencesRow)
            .values(account_id=account_id)
            .on_conflict_do_nothing(index_elements=["account_id"])
        )
        await self.db.execute(
            select(SecurityPreferencesRow.account_id)
            .where(SecurityPreferencesRow.account_id == account_id)
            .with_for_update()
        )
        count = 1
        if kind == "login_failed":
            count = await self._group_failures(account_id, now)
        await self.db.execute(
            insert(SecurityEventRow).values(
                account_id=account_id,
                kind=kind,
                created_at=now,
                session_id=session_id,
                device_name=device.device_name,
                os=device.os,
                version=device.version,
                ip=device.ip,
                region=device.region,
                count=count,
                important=is_important(kind, count, self.failed_logins),
            )
        )

        if kind in {"login", "factors_changed", "approval_changed", "recovery_changed"}:
            row = SecurityEventRow
            kinds = (
                ("login",)
                if kind == "login"
                else ("factors_changed", "approval_changed", "recovery_changed")
            )
            # The account-level preferences lock also serializes threshold crossings.
            total = await self.db.scalar(
                select(func.count())
                .select_from(row)
                .where(
                    row.account_id == account_id,
                    row.kind.in_(kinds),
                    row.created_at > now - timedelta(hours=1),
                )
            )
            if (
                total is not None
                and total >= self.activity_limit
                and not await self.db.scalar(
                    select(row.id)
                    .where(
                        row.account_id == account_id,
                        row.kind == "suspicious",
                        row.created_at > now - timedelta(hours=1),
                    )
                    .limit(1)
                )
            ):
                await self.db.execute(
                    insert(row).values(
                        account_id=account_id,
                        kind="suspicious",
                        created_at=now,
                        session_id=session_id,
                        device_name=device.device_name,
                        os=device.os,
                        version=device.version,
                        ip=device.ip,
                        region=device.region,
                        count=total,
                        important=True,
                    )
                )

    async def _group_failures(self, account_id: UUID, now: datetime) -> int:
        # Keep individual attempts in the journal. Only the most recent warning
        # for this account is shown in the system chat. It gets its own ID so
        # that new attempts after reading the earlier warning are unread again.
        row = SecurityEventRow
        previous = await self.db.execute(
            select(func.count(), func.max(row.id).filter(row.important, ~row.superseded)).where(
                row.account_id == account_id,
                row.kind == "login_failed",
                row.created_at > now - FAILURE_WINDOW,
            )
        )
        attempts, latest = previous.one()._tuple()
        count = attempts + 1
        if latest is not None and is_important("login_failed", count, self.failed_logins):
            await self.db.execute(
                update(row)
                .where(row.account_id == account_id, row.id == latest, row.important)
                .values(superseded=True)
            )
        return count

    async def page(
        self, account_id: UUID, cutoff: datetime, important: bool, before: int | None, limit: int
    ) -> list[SecurityEvent]:
        row = SecurityEventRow
        query = select(row).where(row.account_id == account_id, row.created_at > cutoff)
        if important:
            query = query.where(row.important, ~row.superseded)
        if before is not None:
            query = query.where(row.id < before)
        events = await self.db.scalars(query.order_by(row.id.desc()).limit(limit))
        return [event.domain() for event in events]

    @staticmethod
    def _counters(
        account_id: UUID, cutoff: datetime
    ) -> tuple[ColumnElement[int], ColumnElement[int]]:
        row = SecurityEventRow
        prefs = SecurityPreferencesRow
        position = func.coalesce(
            select(prefs.last_read_id).where(prefs.account_id == account_id).scalar_subquery(), 0
        )
        unread = (
            select(func.count())
            .where(
                row.account_id == account_id,
                row.created_at > cutoff,
                row.important,
                ~row.superseded,
                row.id > position,
            )
            .correlate(None)
            .scalar_subquery()
        )
        return position, unread

    async def read_position(self, account_id: UUID, cutoff: datetime) -> tuple[int, int]:
        position, unread = self._counters(account_id, cutoff)
        return (await self.db.execute(select(position, unread))).one()._tuple()

    async def preview(self, account_id: UUID, cutoff: datetime) -> SecurityPreview | None:
        row = SecurityEventRow
        _, unread = self._counters(account_id, cutoff)
        # Use the account/ID index for both the latest item and the unread suffix.
        statement = (
            select(row.id, row.kind, row.created_at, row.count, unread)
            .where(
                row.account_id == account_id,
                row.created_at > cutoff,
                row.important,
                ~row.superseded,
            )
            .order_by(row.id.desc())
            .limit(1)
        )
        latest = (await self.db.execute(statement)).one_or_none()
        return SecurityPreview(*latest._tuple()) if latest is not None else None

    async def get(self, account_id: UUID, cutoff: datetime, event_id: int) -> SecurityEvent | None:
        row = SecurityEventRow
        event = await self.db.scalar(
            select(row).where(
                row.account_id == account_id, row.created_at > cutoff, row.id == event_id
            )
        )
        return event.domain() if event is not None else None

    async def advance(self, account_id: UUID, event_id: int) -> bool:
        prefs = SecurityPreferencesRow
        advanced = await self.db.scalar(
            update(prefs)
            .where(prefs.account_id == account_id, prefs.last_read_id < event_id)
            .values(last_read_id=event_id)
            .returning(prefs.last_read_id)
        )
        return advanced is not None

    async def cleanup(self, now: datetime, *, batch_size: int = 512) -> int:
        if not 1 <= batch_size <= 512:
            raise ValueError("Invalid security cleanup batch size")
        row = SecurityEventRow
        expired = (
            select(row.id)
            .where(row.created_at <= now - RETENTION)
            .order_by(row.created_at, row.id)
            .limit(batch_size)
            .with_for_update(skip_locked=True)
        )
        removed = await self.db.scalars(
            delete(row)
            .where(row.id.in_(expired))
            .execution_options(synchronize_session=False)
            .returning(row.id)
        )
        return len(removed.all())

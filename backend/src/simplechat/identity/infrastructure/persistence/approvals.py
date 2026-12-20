from datetime import datetime
from uuid import UUID

from sqlalchemy import ColumnElement, DateTime, ForeignKey, String, delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from simplechat.identity.domain.approvals import Approval, Entry, Review
from simplechat.identity.domain.sessions import Client, DeviceInfo
from simplechat.identity.infrastructure.persistence.sessions import SessionRow
from simplechat.shared.database import Base


class ApprovalRow(Base):
    __tablename__ = "approval_requests"
    request_id: Mapped[UUID] = mapped_column(primary_key=True)
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), index=True
    )
    version: Mapped[int]
    session_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), unique=True
    )
    phrase: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    device_name: Mapped[str]
    os: Mapped[str | None]
    app_version: Mapped[str | None]
    ip: Mapped[str | None]
    client: Mapped[Client] = mapped_column(String(3))
    digest: Mapped[bytes]
    granted: Mapped[bool] = mapped_column(server_default="false")

    def domain(self) -> Entry:
        return Entry(
            Approval(
                self.request_id,
                self.phrase,
                self.created_at,
                self.expires_at,
                self.device_name,
                self.client,
                self.session_id,
            ),
            self.account_id,
            self.version,
            self.digest,
            DeviceInfo(self.device_name, self.os, self.app_version, self.ip),
            self.granted,
        )


class ProtectionRow(Base):
    __tablename__ = "protection_operations"
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    operation_id: Mapped[UUID] = mapped_column(primary_key=True)
    completed: Mapped[bool] = mapped_column(server_default="false")
    checks: Mapped[int] = mapped_column(server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


def active_target(now: datetime) -> ColumnElement[bool]:
    return or_(
        ApprovalRow.session_id.is_(None),
        select(SessionRow.id)
        .where(
            SessionRow.id == ApprovalRow.session_id,
            SessionRow.account_id == ApprovalRow.account_id,
            SessionRow.revoked_at.is_(None),
            SessionRow.restricted_until > now,
        )
        .exists(),
    )


class SqlApprovals:
    def __init__(self, session: AsyncSession) -> None:
        self.db = session

    async def put(self, entry: Entry) -> None:
        r = entry.request
        if r.session_id:
            await self.db.execute(delete(ApprovalRow).where(ApprovalRow.session_id == r.session_id))
        self.db.add(
            ApprovalRow(
                request_id=r.request_id,
                account_id=entry.account_id,
                version=entry.version,
                session_id=r.session_id,
                phrase=r.phrase,
                created_at=r.created_at,
                expires_at=r.expires_at,
                device_name=r.device_name,
                os=entry.device.os,
                app_version=entry.device.version,
                ip=entry.device.ip,
                client=r.client,
                digest=entry.digest,
            )
        )

    async def get(self, rid: UUID, now: datetime) -> Entry | None:
        r = await self.db.scalar(
            select(ApprovalRow)
            .where(ApprovalRow.request_id == rid, active_target(now))
            .execution_options(populate_existing=True)
        )
        return r.domain() if r else None

    async def queue(self, owner: UUID, version: int, now: datetime) -> list[Approval]:
        rows = await self.db.scalars(
            select(ApprovalRow)
            .where(
                ApprovalRow.account_id == owner,
                ApprovalRow.version == version,
                ApprovalRow.expires_at > now,
                ~ApprovalRow.granted,
                active_target(now),
            )
            .order_by(ApprovalRow.created_at)
        )
        return [r.domain().request for r in rows]

    async def grant(self, rid: UUID) -> None:
        await self.db.execute(
            update(ApprovalRow).where(ApprovalRow.request_id == rid).values(granted=True)
        )

    async def lift(self, session_id: UUID, owner: UUID, now: datetime) -> bool:
        s = SessionRow
        res = await self.db.scalar(
            update(s)
            .where(
                s.id == session_id,
                s.account_id == owner,
                s.revoked_at.is_(None),
                s.restricted_until > now,
            )
            .values(restricted_until=None)
            .returning(s.id)
        )
        return res is not None

    async def discard(self, rid: UUID) -> None:
        await self.db.execute(delete(ApprovalRow).where(ApprovalRow.request_id == rid))

    async def review(self, owner: UUID) -> Review | None:
        record = await self.db.scalar(
            select(ProtectionRow)
            .where(ProtectionRow.account_id == owner)
            .order_by(ProtectionRow.created_at.desc())
            .limit(1)
        )
        if record is None or record.completed:
            return None
        return Review(record.operation_id, [i for i in range(4) if (1 << i) & record.checks])

    async def save_review(self, owner: UUID, review: Review, finish: bool) -> None:
        await self.db.execute(
            update(ProtectionRow)
            .where(ProtectionRow.account_id == owner, ProtectionRow.operation_id == review.id)
            .values(checks=sum(1 << step for step in review.done), completed=finish)
        )

    async def protect(self, owner: UUID, operation_id: UUID, now: datetime) -> bool:
        result = await self.db.scalar(
            insert(ProtectionRow)
            .values(account_id=owner, operation_id=operation_id, created_at=now)
            .on_conflict_do_nothing()
            .returning(ProtectionRow.operation_id)
        )
        if result is None:
            return False
        await self.db.execute(
            update(ProtectionRow)
            .where(ProtectionRow.account_id == owner, ProtectionRow.operation_id != operation_id)
            .values(completed=True)
        )
        await self.db.execute(delete(ApprovalRow).where(ApprovalRow.account_id == owner))
        return True

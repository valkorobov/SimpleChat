from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    CursorResult,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    delete,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from simplechat.identity.domain.sessions import (
    INACTIVITY,
    Client,
    DeviceInfo,
    PriorOperation,
    Session,
)
from simplechat.identity.infrastructure.persistence.security import SecurityEventRow
from simplechat.shared.database import Base


class SessionRow(Base):
    __tablename__ = "sessions"
    __table_args__ = (
        CheckConstraint("client IN ('ios', 'web')", name="client"),
        Index(
            "ix_sessions_network_activity",
            "last_user_activity_at",
            postgresql_where=text("ip IS NOT NULL"),
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True)
    account_id: Mapped[UUID] = mapped_column(ForeignKey("accounts.id"), index=True)
    client: Mapped[Client] = mapped_column(String(3))
    device_name: Mapped[str] = mapped_column(String(80))
    os: Mapped[str | None] = mapped_column(String(64))
    version: Mapped[str | None] = mapped_column(String(32))
    ip: Mapped[str | None] = mapped_column(String(45))
    region: Mapped[str | None] = mapped_column(String(80))
    restricted_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_user_activity_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    generation: Mapped[int]
    access_hash: Mapped[bytes] = mapped_column(unique=True)
    access_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    def domain(self) -> Session:
        return Session(
            self.id,
            self.account_id,
            self.client,
            self.generation,
            self.last_user_activity_at,
            self.access_expires_at,
            self.revoked_at,
            self.created_at,
            DeviceInfo(self.device_name, self.os, self.version, self.ip, self.region),
            self.restricted_until,
        )


class RefreshRow(Base):
    __tablename__ = "refresh_tokens"
    __table_args__ = (UniqueConstraint("session_id", "generation"),)
    digest: Mapped[bytes] = mapped_column(primary_key=True)
    session_id: Mapped[UUID] = mapped_column(ForeignKey("sessions.id", ondelete="CASCADE"))
    generation: Mapped[int]
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OperationRow(Base):
    __tablename__ = "refresh_operations"
    session_id: Mapped[UUID] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True
    )
    request_id: Mapped[UUID]
    valid_until: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    ciphertext: Mapped[bytes]


class TicketRow(Base):
    __tablename__ = "ws_tickets"
    digest: Mapped[bytes] = mapped_column(primary_key=True)
    session_id: Mapped[UUID] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), index=True
    )
    generation: Mapped[int]
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class SqlSessionStore:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def create(self, session: Session, access: bytes, refresh: bytes) -> None:
        await self.db.execute(
            insert(SessionRow).values(
                id=session.session_id,
                account_id=session.account_id,
                client=session.client,
                device_name=session.device.device_name,
                os=session.device.os,
                version=session.device.version,
                ip=session.device.ip,
                region=session.device.region,
                restricted_until=session.restricted_until,
                created_at=session.created_at,
                last_user_activity_at=session.last_user_activity_at,
                generation=session.generation,
                access_hash=access,
                access_expires_at=session.access_expires_at,
            )
        )
        await self.db.execute(
            insert(RefreshRow).values(
                digest=refresh,
                session_id=session.session_id,
                generation=session.generation,
                issued_at=session.last_user_activity_at,
            )
        )

    async def access(self, digest: bytes) -> Session | None:
        row = await self.db.scalar(select(SessionRow).where(SessionRow.access_hash == digest))
        return row.domain() if row is not None else None

    async def active_batch(self, ids: set[UUID], now: datetime) -> set[tuple[UUID, UUID, int]]:
        s = SessionRow
        rows = await self.db.execute(
            select(s.account_id, s.id, s.generation).where(
                s.id.in_(ids),
                s.revoked_at.is_(None),
                s.access_expires_at > now,
                s.last_user_activity_at > now - INACTIVITY,
            )
        )
        return {r._tuple() for r in rows}

    async def requires_proof(self, account_id: UUID, now: datetime) -> bool:
        row = SecurityEventRow
        return (
            await self.db.scalar(
                select(row.id)
                .where(
                    row.account_id == account_id,
                    row.kind == "suspicious",
                    row.created_at > now - timedelta(hours=1),
                )
                .limit(1)
            )
            is not None
        )

    async def find(self, session_id: UUID) -> Session | None:
        row = await self.db.get(SessionRow, session_id, populate_existing=True)
        return row.domain() if row is not None else None

    async def live_sessions(
        self,
        account_id: UUID,
        now: datetime,
        *,
        ids: set[UUID] | None = None,
        lock: bool = False,
    ) -> list[Session]:
        statement = select(SessionRow).where(
            SessionRow.account_id == account_id,
            SessionRow.revoked_at.is_(None),
            SessionRow.last_user_activity_at > now - INACTIVITY,
        )
        if ids is not None:
            statement = statement.where(SessionRow.id.in_(ids))
        # Concurrent requests targeting each other must lock rows in the same order.
        statement = statement.order_by(SessionRow.id).execution_options(populate_existing=True)
        if lock:
            statement = statement.with_for_update()
        return [row.domain() for row in await self.db.scalars(statement)]

    async def touch(self, session_id: UUID, now: datetime, ip: str | None) -> None:
        result = await self.db.execute(
            update(SessionRow)
            .where(
                SessionRow.id == session_id,
                SessionRow.last_user_activity_at < now,
                SessionRow.revoked_at.is_(None),
            )
            .values(last_user_activity_at=now, ip=ip, region=None)
        )
        if isinstance(result, CursorResult) and result.rowcount == 1:
            self.db.info["session_touched"] = True

    async def lock_rotation(
        self, digest: bytes
    ) -> tuple[Session, int, PriorOperation | None] | None:
        # The token maps to an immutable generation. Lock its parent before
        # reading the last operation, including when a second tab races us.
        result = await self.db.execute(
            select(SessionRow, RefreshRow.generation)
            .join(RefreshRow, RefreshRow.session_id == SessionRow.id)
            .where(RefreshRow.digest == digest)
            .with_for_update(of=SessionRow)
            .execution_options(populate_existing=True)
        )
        found = result.one_or_none()
        if found is None:
            return None
        row, generation = found
        previous = await self.db.get(OperationRow, row.id, populate_existing=True)
        op = (
            None
            if previous is None
            else PriorOperation(previous.request_id, previous.valid_until, previous.ciphertext)
        )
        return row.domain(), generation, op

    async def rotate(
        self,
        session: Session,
        now: datetime,
        access: bytes,
        expires: datetime,
        refresh: bytes,
        op: PriorOperation,
    ) -> None:
        sid = session.session_id
        generation = session.generation + 1
        await self.db.execute(
            update(SessionRow)
            .where(SessionRow.id == sid)
            .values(access_hash=access, access_expires_at=expires, generation=generation)
        )
        await self.db.execute(
            update(RefreshRow)
            .where(RefreshRow.session_id == sid, RefreshRow.generation == session.generation)
            .values(consumed_at=now)
        )
        await self.db.execute(
            insert(RefreshRow).values(
                digest=refresh, session_id=sid, generation=generation, issued_at=now
            )
        )
        values = dict(
            request_id=op.request_id, ciphertext=op.ciphertext, valid_until=op.valid_until
        )
        await self.db.execute(
            insert(OperationRow)
            .values(session_id=sid, **values)
            .on_conflict_do_update(index_elements=["session_id"], set_=values)
        )
        await self.db.execute(delete(TicketRow).where(TicketRow.session_id == sid))

    async def revoke(self, session_id: UUID, now: datetime) -> None:
        await self.db.execute(
            update(SessionRow)
            .where(SessionRow.id == session_id, SessionRow.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        await self.db.execute(delete(OperationRow).where(OperationRow.session_id == session_id))
        await self.db.execute(delete(TicketRow).where(TicketRow.session_id == session_id))

    async def add_ticket(self, session: Session, digest: bytes, expires: datetime) -> None:
        await self.db.execute(
            insert(TicketRow).values(
                digest=digest,
                session_id=session.session_id,
                generation=session.generation,
                expires_at=expires,
            )
        )

    async def take_ticket(self, digest: bytes, now: datetime) -> Session | None:
        result = await self.db.execute(
            delete(TicketRow)
            .where(TicketRow.digest == digest, TicketRow.expires_at > now)
            .returning(TicketRow.session_id, TicketRow.generation)
        )
        ticket = result.one_or_none()
        if ticket is None:
            return None
        session = await self.find(ticket.session_id)
        if session is None or session.generation != ticket.generation:
            return None
        return session

    async def cleanup(self, now: datetime) -> None:
        # Network details are refreshed only together with real user activity.
        await self.db.execute(
            update(SessionRow)
            .where(
                SessionRow.ip.is_not(None),
                SessionRow.last_user_activity_at <= now - INACTIVITY,
            )
            .values(ip=None, region=None)
        )
        await self.db.execute(delete(OperationRow).where(OperationRow.valid_until <= now))
        await self.db.execute(delete(TicketRow).where(TicketRow.expires_at <= now))

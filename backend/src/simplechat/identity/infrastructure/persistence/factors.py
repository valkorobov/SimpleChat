from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, DateTime, ForeignKey, String, delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from simplechat.identity.domain.factors import Challenge, Key, State
from simplechat.identity.infrastructure.persistence.models import AccountRow
from simplechat.shared.database import Base
from simplechat.shared.errors import AppError


class KeyRow(Base):
    __tablename__ = "auth_keys"
    id: Mapped[UUID] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    trusted: Mapped[bool]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), index=True
    )
    credential_id: Mapped[bytes] = mapped_column(unique=True)
    public_key: Mapped[bytes]
    counter: Mapped[int] = mapped_column(BigInteger)


class ChallengeRow(Base):
    __tablename__ = "auth_challenges"
    id: Mapped[UUID] = mapped_column(primary_key=True)
    action: Mapped[str] = mapped_column(String(64))
    target: Mapped[UUID | None]
    account_id: Mapped[UUID | None] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"))
    session_id: Mapped[UUID | None]
    version: Mapped[int | None]
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    data: Mapped[bytes]


class SqlFactorStore:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def lock(self, account_id: UUID) -> State:
        row = await self.db.scalar(
            select(AccountRow)
            .where(AccountRow.id == account_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
        if row is None:
            raise AppError("invalid_credentials", 401)
        return State(
            row.id,
            row.security_version,
            row.password_hash,
            row.totp_secret,
            row.totp_step,
            row.approval_required,
        )

    async def by_login(self, login: str) -> UUID | None:
        return (
            await self.db.execute(select(AccountRow.id).where(AccountRow.login == login))
        ).scalar_one_or_none()

    async def save(self, state: State) -> None:
        await self.db.execute(
            update(AccountRow)
            .where(AccountRow.id == state.account_id)
            .values(
                security_version=state.version,
                password_hash=state.password_hash,
                totp_secret=state.totp,
                totp_step=state.last_step,
                approval_required=state.approval,
            )
        )

    async def keys(self, account_id: UUID) -> list[Key]:
        rows = await self.db.scalars(
            select(KeyRow).where(KeyRow.account_id == account_id).order_by(KeyRow.created_at)
        )
        return [
            Key(
                r.id,
                r.name,
                r.trusted,
                r.created_at,
                r.last_used_at,
                r.account_id,
                r.credential_id,
                r.public_key,
                r.counter,
            )
            for r in rows
        ]

    async def owner(self, credential_id: bytes) -> UUID | None:
        return (
            await self.db.execute(
                select(KeyRow.account_id).where(KeyRow.credential_id == credential_id)
            )
        ).scalar_one_or_none()

    async def put(self, key: Key) -> None:
        added = await self.db.scalar(
            insert(KeyRow)
            .values(
                id=key.id,
                name=key.name,
                trusted=key.trusted,
                created_at=key.created_at,
                account_id=key.account_id,
                credential_id=key.credential_id,
                public_key=key.public_key,
                counter=key.counter,
            )
            .on_conflict_do_nothing()
            .returning(KeyRow.id)
        )
        if not added:
            raise AppError("key_registered", 409)

    async def update(self, key: Key) -> None:
        await self.db.execute(
            update(KeyRow)
            .where(KeyRow.id == key.id)
            .values(name=key.name, counter=key.counter, last_used_at=key.last_used_at)
        )

    async def clear_keys(self, account_id: UUID) -> None:
        await self.db.execute(delete(KeyRow).where(KeyRow.account_id == account_id))

    async def remove(self, key: Key) -> None:
        await self.db.execute(delete(KeyRow).where(KeyRow.id == key.id))

    async def issue(self, challenge: Challenge) -> None:
        self.db.add(
            ChallengeRow(
                id=challenge.id,
                action=challenge.action,
                target=challenge.target,
                account_id=challenge.account_id,
                session_id=challenge.session_id,
                version=challenge.version,
                expires_at=challenge.expires_at,
                data=challenge.data,
            )
        )

    async def take(self, id: UUID) -> Challenge | None:
        row = await self.db.scalar(
            delete(ChallengeRow).where(ChallengeRow.id == id).returning(ChallengeRow)
        )
        if row is None:
            return None
        return Challenge(
            row.id,
            row.action,
            row.target,
            row.account_id,
            row.session_id,
            row.version,
            row.expires_at,
            row.data,
        )

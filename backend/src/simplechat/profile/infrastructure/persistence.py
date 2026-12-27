import asyncio
from dataclasses import asdict, dataclass
from uuid import UUID

from asyncpg import PostgresError
from sqlalchemy import BigInteger, CheckConstraint, String, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from simplechat.profile.application import PAGE_SIZE, Entry
from simplechat.shared import telemetry
from simplechat.shared.database import Base


class PublicProfile(Base):
    __tablename__ = "public_profiles"
    __table_args__ = (
        CheckConstraint("username ~ '^[a-z0-9_]{4,32}$'", name="username_format"),
        CheckConstraint("char_length(display_name) BETWEEN 1 AND 80", name="name_length"),
        CheckConstraint("profile_version > 0", name="positive_version"),
    )

    account_id: Mapped[UUID] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(32), unique=True)
    display_name: Mapped[str] = mapped_column(String(80))
    profile_version: Mapped[int] = mapped_column(BigInteger)

    def entry(self) -> Entry:
        return Entry(self.account_id, self.username, self.display_name, self.profile_version)


async def upsert(session: AsyncSession, entries: list[Entry]) -> None:
    change = insert(PublicProfile).values([asdict(entry) for entry in entries])
    await session.execute(
        change.on_conflict_do_update(
            index_elements=[PublicProfile.account_id],
            set_={
                field: change.excluded[field]
                for field in ("username", "display_name", "profile_version")
            },
            where=PublicProfile.profile_version < change.excluded.profile_version,
        )
    )


@dataclass(slots=True)
class SqlProjection:
    database: async_sessionmaker[AsyncSession]

    async def cached(self, key: UUID | str) -> Entry | None:
        column = PublicProfile.account_id if isinstance(key, UUID) else PublicProfile.username
        try:
            async with asyncio.timeout(0.25), self.database() as session:
                row = await session.scalar(select(PublicProfile).where(column == key))
                return row.entry() if row is not None else None
        except (OSError, SQLAlchemyError, PostgresError) as error:
            telemetry.failure("profile.read", error)
            return None

    async def merge(self, entries: list[Entry]) -> None:
        async with self.database.begin() as session:
            await upsert(session, entries)

    async def page(self, after: UUID | None) -> list[Entry]:
        query = select(PublicProfile).order_by(PublicProfile.account_id).limit(PAGE_SIZE)
        if after is not None:
            query = query.where(PublicProfile.account_id > after)
        async with self.database() as session:
            return [row.entry() for row in await session.scalars(query)]

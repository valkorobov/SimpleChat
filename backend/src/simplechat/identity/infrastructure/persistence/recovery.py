from dataclasses import asdict, fields
from datetime import datetime
from uuid import UUID

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    LargeBinary,
    String,
    Uuid,
    delete,
    insert,
    or_,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from simplechat.identity.domain.recovery import (
    SETUP_LIFETIME,
    Contact,
    Method,
    Overview,
    Owner,
    Purpose,
    Recovery,
    RequestInfo,
)
from simplechat.shared.database import Base
from simplechat.shared.errors import AppError

from .models import AccountRow, ProfileRow


class CodeBatch(Base):
    __tablename__ = "recovery_codes"
    __table_args__ = (
        Index(
            "uq_confirmed_codes",
            "account_id",
            unique=True,
            postgresql_where=text("session_id IS NULL"),
        ),
    )
    batch_id: Mapped[UUID] = mapped_column(primary_key=True)
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), index=True
    )
    hashes: Mapped[list[bytes]] = mapped_column(ARRAY(LargeBinary))
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    session_id: Mapped[UUID | None]
    version: Mapped[int | None]


class Pair(Base):
    __tablename__ = "recovery_contacts"
    owner: Mapped[UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    contact: Mapped[UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    accepted: Mapped[bool]


class Attempt(Base):
    """Votes and the optional setup grant are under the same row lock as cancellation."""

    __tablename__ = "recovery_requests"
    request_id: Mapped[UUID] = mapped_column(primary_key=True)
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), index=True
    )
    version: Mapped[int]
    purpose: Mapped[Purpose] = mapped_column(String(12))
    method: Mapped[Method] = mapped_column(String(12))
    phrase: Mapped[str]
    public_key: Mapped[bytes]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    contacts: Mapped[list[UUID]] = mapped_column(ARRAY(Uuid))
    voters: Mapped[list[UUID]] = mapped_column(ARRAY(Uuid))
    ready_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    session_hash: Mapped[bytes | None]
    session_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    totp: Mapped[bytes | None]
    hashes: Mapped[list[bytes]] = mapped_column(ARRAY(LargeBinary))


class SqlRecoveryStore:
    def __init__(self, session: AsyncSession):
        self.db = session

    def verify(self, key: bytes, message: bytes, signature: bytes) -> bool:
        try:
            Ed25519PublicKey.from_public_bytes(key).verify(signature, message)
            return True
        except (InvalidSignature, ValueError):
            return False

    async def _current(self, owner: UUID) -> CodeBatch | None:
        rows = await self.db.scalars(
            select(CodeBatch).where(CodeBatch.account_id == owner, CodeBatch.session_id.is_(None))
        )
        return rows.one_or_none()

    async def codes_ready(self, account_id: UUID) -> bool:
        batch = await self._current(account_id)
        return bool(batch and batch.hashes)

    async def stage(
        self, owner: UUID, batch: UUID, sid: UUID, version: int, hashes: list[bytes], now: datetime
    ) -> None:
        await self.db.execute(
            delete(CodeBatch).where(CodeBatch.account_id == owner, CodeBatch.session_id == sid)
        )
        await self.db.execute(
            insert(CodeBatch).values(
                account_id=owner,
                batch_id=batch,
                session_id=sid,
                version=version,
                hashes=hashes,
                issued_at=now,
            )
        )

    async def staged(
        self, owner: UUID, batch: UUID, sid: UUID, version: int, now: datetime
    ) -> list[bytes]:
        row = await self.db.get(CodeBatch, batch)
        if (
            not row
            or row.account_id != owner
            or row.session_id != sid
            or row.version != version
            or now >= row.issued_at + SETUP_LIFETIME
        ):
            raise AppError("invalid_batch")
        return row.hashes

    async def activate(self, owner: UUID, batch: UUID, hashes: list[bytes], now: datetime) -> None:
        await self.db.execute(delete(CodeBatch).where(CodeBatch.account_id == owner))
        await self.db.execute(
            insert(CodeBatch).values(account_id=owner, batch_id=batch, hashes=hashes, issued_at=now)
        )

    async def consume(self, owner: UUID, code: bytes) -> bool:
        # All code changes first lock the account. A cancelled recovery never restores this hash.
        batch = await self._current(owner)
        if not batch or code not in batch.hashes:
            return False
        batch.hashes = [h for h in batch.hashes if h != code]
        return True

    async def contacts(self, owner: UUID, *, reverse: bool = False) -> list[Contact]:
        who, other = (Pair.contact, Pair.owner) if reverse else (Pair.owner, Pair.contact)
        query = (
            select(ProfileRow, Pair.accepted)
            .join(Pair, ProfileRow.account_id == other)
            .where(who == owner)
            .order_by(ProfileRow.username)
        )
        return [
            Contact(p.account_id, p.username, p.display_name, accepted)
            for p, accepted in await self.db.execute(query)
        ]

    async def change(self, owner: UUID, other: UUID, action: str) -> None:
        existing = await self.db.get(Pair, (owner, other))
        if action == "invite":
            if not await self.db.get(ProfileRow, other):
                raise AppError("profile_not_found", 404)
            if existing or len(await self.contacts(owner)) >= 3:
                raise AppError("invalid_contact", 409)
            self.db.add(Pair(owner=owner, contact=other, accepted=False))
        elif not existing:
            raise AppError("contact_not_found", 404)
        elif action == "accept":
            if existing.accepted:
                raise AppError("invalid_contact", 409)
            existing.accepted = True
        else:
            await self.db.delete(existing)

    async def overview(self, who: UUID, now: datetime) -> Overview:
        batch = await self._current(who)
        query = (
            select(Attempt, ProfileRow)
            .join(AccountRow, AccountRow.id == Attempt.account_id)
            .join(ProfileRow, ProfileRow.account_id == Attempt.account_id)
            .where(
                Attempt.version == AccountRow.security_version,
                Attempt.expires_at > now,
                or_(Attempt.session_until.is_(None), Attempt.session_until > now),
                or_(Attempt.account_id == who, Attempt.contacts.any_() == who),
            )
            .order_by(Attempt.created_at.desc())
        )
        own: list[RequestInfo] = []
        other: list[RequestInfo] = []
        for r, p in await self.db.execute(query):
            owner = Owner(p.account_id, p.username, p.display_name)
            item = RequestInfo(
                r.request_id,
                owner,
                r.method,
                r.purpose,
                r.phrase,
                r.created_at,
                r.expires_at,
                r.ready_at,
                who in r.voters,
            )
            (own if r.account_id == who else other).append(item)
        return Overview(
            len(batch.hashes) if batch else 0,
            batch.issued_at if batch else None,
            await self.contacts(who),
            await self.contacts(who, reverse=True),
            own,
            other,
        )

    async def get(self, rid: UUID, *, lock: bool = False) -> Recovery | None:
        r = await self.db.get(Attempt, rid, with_for_update=lock, populate_existing=True)
        return Recovery(**{f.name: getattr(r, f.name) for f in fields(Recovery)}) if r else None

    async def save(self, request: Recovery) -> None:
        data = asdict(request)
        stmt = upsert(Attempt).values(**data)
        await self.db.execute(
            stmt.on_conflict_do_update(index_elements=[Attempt.request_id], set_=data)
        )

    async def discard(self, rid: UUID) -> None:
        await self.db.execute(delete(Attempt).where(Attempt.request_id == rid))

    async def invalidate(self, owner: UUID) -> None:
        await self.db.execute(delete(Attempt).where(Attempt.account_id == owner))

    async def busy(self, owner: UUID, version: int, now: datetime) -> bool:
        query = select(Attempt.request_id).where(
            Attempt.account_id == owner,
            Attempt.method == "contacts",
            Attempt.version == version,
            Attempt.expires_at > now,
            or_(Attempt.session_until.is_(None), Attempt.session_until > now),
        )
        return await self.db.scalar(query) is not None

    async def cleanup(self, now: datetime) -> None:
        await self.db.execute(
            delete(CodeBatch).where(
                CodeBatch.session_id.is_not(None), CodeBatch.issued_at <= now - SETUP_LIFETIME
            )
        )
        await self.db.execute(
            delete(Attempt).where(or_(Attempt.expires_at <= now, Attempt.session_until <= now))
        )

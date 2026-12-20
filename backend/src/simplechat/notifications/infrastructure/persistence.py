"""Each registration has its own identity so reassignment cannot transfer queued alerts."""

import hashlib
import hmac
import os
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    UniqueConstraint,
    delete,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from simplechat.notifications.application.delivery import PushAccess
from simplechat.notifications.application.use_cases import Principal
from simplechat.shared.database import Base, DeferredOperation
from simplechat.shared.errors import AppError


class PushDevice(Base):
    __tablename__ = "push_devices"
    id: Mapped[UUID] = mapped_column(primary_key=True)
    account_id: Mapped[UUID] = mapped_column(index=True)
    session_id: Mapped[UUID] = mapped_column(unique=True)
    digest: Mapped[bytes] = mapped_column(unique=True)
    ciphertext: Mapped[bytes]
    registered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("clock_timestamp()")
    )
    bound_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("clock_timestamp()")
    )


class PushJob(DeferredOperation, Base):
    __tablename__ = "push_jobs"
    __table_args__ = (
        UniqueConstraint("device_id", "message_id"),
        UniqueConstraint("device_id", "event_id"),
        CheckConstraint(
            "(message_id IS NOT NULL AND membership_id IS NOT NULL AND event_id IS NULL) OR (message_id IS NULL AND membership_id IS NULL AND event_id IS NOT NULL)",
            name="target",
        ),
        Index("ix_push_jobs_ready", "available_at", postgresql_where=text("failed_at IS NULL")),
        Index(None, "created_at"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("gen_random_uuid()"))
    device_id: Mapped[UUID] = mapped_column(ForeignKey("push_devices.id", ondelete="CASCADE"))
    message_id: Mapped[UUID | None]
    membership_id: Mapped[UUID | None]
    event_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    lease: Mapped[UUID | None]
    attempts: Mapped[int] = mapped_column(server_default="0")
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None]


type TokenKey = AESGCM | bytes


def token_cipher(key: TokenKey) -> AESGCM:
    if isinstance(key, AESGCM):
        return key
    return AESGCM(hmac.digest(key, b"simplechat.apns.token.v1", "sha256"))


async def lock_registration(session: AsyncSession, session_id: UUID) -> None:
    # Serializes in-flight registrations with async session.revoked, even when
    # the registration row doesn't exist yet. Separate namespace from token locks.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(1622, hashtext(:sid))"), {"sid": str(session_id)}
    )


async def schedule(
    session: AsyncSession,
    account_id: UUID,
    created_at: datetime,
    *,
    message_id: UUID | None = None,
    membership_id: UUID | None = None,
    event_id: int | None = None,
) -> None:
    # No new installations or reassigned tokens may inherit earlier alerts.
    # The caller inserts the inbox marker in this same transaction.
    await session.execute(
        text("""
            INSERT INTO push_jobs(device_id, message_id, membership_id, event_id, created_at)
            SELECT d.id, :message, :membership, :event, :created
            FROM push_devices d
            WHERE d.account_id=:account AND d.bound_at<=:created
              AND :created > now()-interval '24 hours'
            ORDER BY d.id FOR KEY SHARE OF d
            ON CONFLICT DO NOTHING
        """),
        dict(
            account=account_id,
            created=created_at,
            message=message_id,
            membership=membership_id,
            event=event_id,
        ),
    )


class SqlPushStore:
    def __init__(
        self, session: AsyncSession, key: TokenKey, access: PushAccess | None = None
    ) -> None:
        self.session = session
        self.key = key
        self.access = access

    async def _authorize(self, principal: Principal) -> None:
        db = self.session
        if self.access is not None:
            await lock_registration(db, principal.session_id)
            if not await self.access.allowed(
                principal.account_id, principal.session_id, generation=principal.generation
            ):
                raise AppError("unauthorized", 401)
            return
        owner = await db.scalar(
            text("""
            SELECT id FROM sessions WHERE id=:sid AND account_id=:account AND client='ios'
              AND generation=:generation AND revoked_at IS NULL
              AND last_user_activity_at > now() - interval '2160 hours' FOR UPDATE
        """),
            dict(
                sid=principal.session_id,
                account=principal.account_id,
                generation=principal.generation,
            ),
        )
        if not owner:
            raise AppError("unauthorized", 401)

    async def bind(self, principal: Principal, token: bytes | None) -> None:
        # Serialize sessions registering the same token even when no device row exists.
        db = self.session
        digest = hashlib.sha256(token).digest() if token is not None else None
        if digest:
            await db.execute(
                text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": int.from_bytes(digest[:8], signed=True)},
            )
        await self._authorize(principal)
        owner = principal.session_id
        existing = await db.scalars(
            select(PushDevice)
            .where((PushDevice.session_id == owner) | (PushDevice.digest == digest))
            .order_by(PushDevice.id)
            .with_for_update()
        )
        for device in existing:
            if device.session_id == owner and device.digest == digest:
                # A retry from the same installation must not lose pending notifications.
                await db.execute(
                    text("UPDATE push_devices SET registered_at = clock_timestamp() WHERE id=:id"),
                    {"id": device.id},
                )
                return
            await db.delete(device)
        if token is not None:
            await db.flush()
            device_id, nonce = uuid4(), os.urandom(12)
            ciphertext = nonce + token_cipher(self.key).encrypt(nonce, token, device_id.bytes)
            db.add(
                PushDevice(
                    id=device_id,
                    account_id=principal.account_id,
                    session_id=owner,
                    digest=digest,
                    ciphertext=ciphertext,
                )
            )


async def cleanup(session: AsyncSession, now: datetime) -> None:
    await session.execute(delete(PushJob).where(PushJob.created_at <= now - timedelta(hours=24)))
    await session.execute(
        text("""
        DELETE FROM push_devices d WHERE NOT EXISTS (
            SELECT 1 FROM sessions s WHERE s.id = d.session_id
            AND s.revoked_at IS NULL AND s.last_user_activity_at > :cutoff
        )
    """),
        {"cutoff": now - timedelta(days=90)},
    )

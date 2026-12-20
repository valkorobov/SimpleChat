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

from simplechat.notifications.application.use_cases import Principal
from simplechat.shared.database import Base
from simplechat.shared.errors import AppError


class PushDevice(Base):
    __tablename__ = "push_devices"
    id: Mapped[UUID] = mapped_column(primary_key=True)
    account_id: Mapped[UUID] = mapped_column(ForeignKey("accounts.id"), index=True)
    session_id: Mapped[UUID] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), unique=True
    )
    digest: Mapped[bytes] = mapped_column(unique=True)
    ciphertext: Mapped[bytes]
    registered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("clock_timestamp()")
    )


class PushJob(Base):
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


def token_cipher(key: bytes) -> AESGCM:
    return AESGCM(hmac.digest(key, b"simplechat.apns.token.v1", "sha256"))


class SqlPushStore:
    def __init__(self, session: AsyncSession, key: bytes) -> None:
        self.session = session
        self.key = key

    async def bind(self, principal: Principal, token: bytes | None) -> None:
        # Serialize sessions registering the same token even when no device row exists.
        db = self.session
        digest = hashlib.sha256(token).digest() if token is not None else None
        if digest:
            await db.execute(
                text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": int.from_bytes(digest[:8], signed=True)},
            )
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
        DELETE FROM push_devices d USING sessions s WHERE s.id = d.session_id
        AND (s.revoked_at IS NOT NULL OR s.last_user_activity_at <= :cutoff)
    """),
        {"cutoff": now - timedelta(days=90)},
    )

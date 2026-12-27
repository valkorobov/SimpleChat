"""Each registration has its own identity so reassignment cannot transfer queued alerts."""

import hashlib
import os
from datetime import datetime
from uuid import UUID, uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    UniqueConstraint,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from simplechat.notifications.application.delivery import PushAccess
from simplechat.notifications.application.use_cases import PreviewSettings, Principal
from simplechat.shared.database import Base, DeferredOperation
from simplechat.shared.errors import AppError


class PushDevice(Base):
    __tablename__ = "push_devices"
    __table_args__ = (
        CheckConstraint(
            "(preview_version IS NULL AND preview_public_key IS NULL) OR "
            "(preview_version IS NOT NULL AND preview_version = 1 AND "
            "(preview_public_key IS NULL OR octet_length(preview_public_key) = 65))",
            name="preview",
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True)
    account_id: Mapped[UUID] = mapped_column(index=True)
    session_id: Mapped[UUID] = mapped_column(unique=True)
    digest: Mapped[bytes] = mapped_column(unique=True)
    ciphertext: Mapped[bytes]
    preview_version: Mapped[int | None]
    preview_public_key: Mapped[bytes | None]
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
        UniqueConstraint("device_id", "membership_id", "membership_seq"),
        CheckConstraint(
            "num_nonnulls(message_id, membership_seq, event_id) = 1 "
            "AND (membership_id IS NULL) = (event_id IS NOT NULL) "
            "AND (membership_seq IS NULL OR membership_seq > 0)",
            name="target",
        ),
        Index("ix_push_jobs_ready", "available_at", postgresql_where=text("failed_at IS NULL")),
        Index(None, "created_at"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("gen_random_uuid()"))
    device_id: Mapped[UUID] = mapped_column(ForeignKey("push_devices.id", ondelete="CASCADE"))
    message_id: Mapped[UUID | None]
    membership_id: Mapped[UUID | None]
    membership_seq: Mapped[int | None] = mapped_column(BigInteger)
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
    membership_seq: int | None = None,
    event_id: int | None = None,
) -> None:
    # No new installations or reassigned tokens may inherit earlier alerts.
    # The caller inserts the inbox marker in this same transaction.
    await session.execute(
        text("""
            INSERT INTO push_jobs(
                device_id, message_id, membership_id, membership_seq, event_id, created_at
            )
            SELECT d.id, :message, :membership, :seq, :event, :created
            FROM push_devices d
            WHERE d.account_id=:account AND d.bound_at<=:created
              AND (CAST(:seq AS bigint) IS NULL OR d.preview_version = 1)
              AND :created > now()-interval '24 hours'
            ORDER BY d.id FOR KEY SHARE OF d
            ON CONFLICT DO NOTHING
        """),
        dict(
            account=account_id,
            created=created_at,
            message=message_id,
            membership=membership_id,
            seq=membership_seq,
            event=event_id,
        ),
    )


class SqlPushStore:
    def __init__(self, session: AsyncSession, key: AESGCM, access: PushAccess) -> None:
        self.session = session
        self.key = key
        self.access = access

    async def _authorize(self, principal: Principal) -> None:
        await lock_registration(self.session, principal.session_id)
        if not await self.access.allowed(
            principal.account_id, principal.session_id, generation=principal.generation
        ):
            raise AppError("unauthorized", 401)

    async def bind(
        self, principal: Principal, token: bytes | None, preview: PreviewSettings | None = None
    ) -> None:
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
        version = preview.version if preview else None
        public_key = preview.public_key if preview else None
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
                    text("""
                        UPDATE push_devices SET registered_at = clock_timestamp(),
                            preview_version = :version, preview_public_key = :public_key
                        WHERE id=:id
                    """),
                    {"id": device.id, "version": version, "public_key": public_key},
                )
                return
            await db.delete(device)
        if token is not None:
            await db.flush()
            device_id, nonce = uuid4(), os.urandom(12)
            ciphertext = nonce + self.key.encrypt(nonce, token, device_id.bytes)
            db.add(
                PushDevice(
                    id=device_id,
                    account_id=principal.account_id,
                    session_id=owner,
                    digest=digest,
                    ciphertext=ciphertext,
                    preview_version=version,
                    preview_public_key=public_key,
                )
            )

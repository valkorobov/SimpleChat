from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, Index, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from simplechat.media.domain import Purpose, Status
from simplechat.shared.database import Base, DeferredOperation


class MediaJob(DeferredOperation, Base):
    """Media's durable command or finished result, independent of Chat's asset row."""

    __tablename__ = "media_jobs"
    __table_args__ = (
        Index(
            "ix_media_jobs_due", "available_at", postgresql_where=text("available_at IS NOT NULL")
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(32))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease: Mapped[UUID | None]


class AssetRow(Base):
    __tablename__ = "media_assets"
    __table_args__ = (
        Index(None, "status", "available_at"),
        Index(None, "owner_id", "created_at"),
        Index(
            "uq_asset_forward",
            "owner_id",
            "forward_key",
            unique=True,
            postgresql_where=text("forward_key IS NOT NULL"),
        ),
        Index(
            "uq_group_avatar",
            "chat_id",
            unique=True,
            postgresql_where=text("kind='avatar' and status='attached' and chat_id is not null"),
        ),
        Index(
            "uq_profile_avatar",
            "owner_id",
            unique=True,
            postgresql_where=text("kind='avatar' and status='attached' and chat_id is null"),
        ),
        CheckConstraint(
            "status IN ('pending','processing','ready','attached','rejected','cancelled','expired')",
            name="status",
        ),
        CheckConstraint("size > 0 AND size <= 104857600", name="size"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True)
    upload_id: Mapped[UUID] = mapped_column(unique=True)
    owner_id: Mapped[UUID] = mapped_column()
    # Retain deletion jobs after the chat or message itself has been purged.
    chat_id: Mapped[UUID | None] = mapped_column(index=True)
    membership_id: Mapped[UUID | None]
    message_id: Mapped[UUID | None] = mapped_column(unique=True)
    name: Mapped[str] = mapped_column(String(255))
    kind: Mapped[Purpose] = mapped_column(String(12))
    size: Mapped[int]
    mime: Mapped[str] = mapped_column(String(128))
    status: Mapped[Status] = mapped_column(String(12))
    reason: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    lease: Mapped[UUID | None]
    digest: Mapped[str | None] = mapped_column(String(64))
    content_type: Mapped[str | None] = mapped_column(String(128))
    content_size: Mapped[int | None]
    has_preview: Mapped[bool] = mapped_column(default=False)
    width: Mapped[int | None]
    height: Mapped[int | None]
    duration: Mapped[float | None]
    waveform: Mapped[list[int] | None] = mapped_column(JSONB, nullable=True)
    forward_key: Mapped[UUID | None]
    forward_digest: Mapped[bytes | None]
    copy_from: Mapped[UUID | None]
    input_removed: Mapped[bool] = mapped_column(default=False)
    removed: Mapped[bool] = mapped_column(default=False)

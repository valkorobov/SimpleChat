from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from simplechat.messaging.domain import MessageKind
from simplechat.shared.database import Base


class MessageRow(Base):
    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint("sender_id", "client_message_id"),
        UniqueConstraint("chat_id", "created_seq"),
        Index("ix_messages_chat_sender_seq", "chat_id", "sender_id", "created_seq"),
        Index(
            "ix_messages_reply_to_message_id",
            "reply_to_message_id",
            postgresql_where=text("reply_to_message_id IS NOT NULL"),
        ),
        CheckConstraint("created_seq > 0 AND updated_seq >= created_seq", name="sequence"),
        CheckConstraint("content_version >= 1", name="version"),
        CheckConstraint("octet_length(submission_digest) = 32", name="digest_length"),
        CheckConstraint(
            "(deleted_at IS NULL AND ("
            "(kind='text' AND asset_id IS NULL AND sticker_id IS NULL AND char_length(text) BETWEEN 1 AND 4096 AND text ~ '\\S') OR "
            "(kind='voice' AND asset_id IS NOT NULL AND sticker_id IS NULL AND text='' AND mentions='[]'::jsonb) OR "
            "(kind IN ('photo','video','file') AND asset_id IS NOT NULL AND sticker_id IS NULL AND char_length(text) <= 1024) OR "
            "(kind='sticker' AND asset_id IS NULL AND sticker_id IS NOT NULL AND text='')) AND position(chr(13) in text)=0)"
            " OR (deleted_at IS NOT NULL AND text='' AND asset_id IS NULL AND sticker_id IS NULL AND mentions='[]'::jsonb)",
            name="text_content",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    chat_id: Mapped[UUID] = mapped_column(ForeignKey("chats.id"))
    sender_id: Mapped[UUID] = mapped_column()
    client_message_id: Mapped[UUID]
    submission_digest: Mapped[bytes] = mapped_column(LargeBinary)
    reply_to_message_id: Mapped[UUID | None] = mapped_column(ForeignKey("messages.id"))
    forward_author: Mapped[str | None] = mapped_column(Text)
    origin_chat: Mapped[UUID | None]
    origin_message: Mapped[UUID | None]
    origin_title: Mapped[str | None] = mapped_column(Text)
    kind: Mapped[MessageKind] = mapped_column(String(16))
    asset_id: Mapped[UUID | None] = mapped_column(ForeignKey("media_assets.id"), unique=True)
    sticker_id: Mapped[str | None] = mapped_column(String(40))
    text: Mapped[str] = mapped_column(Text)
    created_seq: Mapped[int] = mapped_column(BigInteger)
    updated_seq: Mapped[int] = mapped_column(BigInteger)
    content_version: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_by: Mapped[UUID | None]
    deleted_membership_id: Mapped[UUID | None]
    mentions: Mapped[list[dict[str, str | int]]] = mapped_column(JSONB, server_default="[]")


class ReactionRow(Base):
    __tablename__ = "message_reactions"
    __table_args__ = (
        CheckConstraint(
            "emoji_id IN ('like','heart','laugh','wow','sad','fire','clap','thanks')", name="emoji"
        ),
    )
    message_id: Mapped[UUID] = mapped_column(
        ForeignKey("messages.id", ondelete="CASCADE"), primary_key=True
    )
    account_id: Mapped[UUID] = mapped_column(primary_key=True)
    emoji_id: Mapped[str] = mapped_column(String(12), primary_key=True)


class VoiceTranscriptionRow(Base):
    """Pending jobs depend on the requesting membership. Completed results do not."""

    __tablename__ = "voice_transcriptions"
    __table_args__ = (
        Index("uq_voice_running", "state", unique=True, postgresql_where=text("state='running'")),
        Index(
            "ix_voice_pending", "created_at", postgresql_where=text("state IN ('queued','running')")
        ),
        Index("ix_voice_expires", "expires_at"),
        Index(
            "ix_voice_requester",
            "membership_id",
            postgresql_where=text("membership_id IS NOT NULL"),
        ),
    )

    message_id: Mapped[UUID] = mapped_column(
        ForeignKey("messages.id", ondelete="CASCADE"), primary_key=True
    )
    asset_id: Mapped[UUID]
    job_id: Mapped[UUID] = mapped_column(unique=True)
    model: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text)
    account_id: Mapped[UUID | None]
    membership_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("memberships.id", ondelete="CASCADE")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int]
    lease: Mapped[UUID | None]
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    receipt: Mapped[bytes | None] = mapped_column(LargeBinary)
    transcript: Mapped[str | None] = mapped_column(Text)
    failure: Mapped[str | None] = mapped_column(Text)

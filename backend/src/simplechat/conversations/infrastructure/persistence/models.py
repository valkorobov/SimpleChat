from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import INT8MULTIRANGE, Range
from sqlalchemy.orm import Mapped, mapped_column

from simplechat.conversations.domain import Role
from simplechat.shared.database import Base


class ChatRow(Base):
    __tablename__ = "chats"
    __table_args__ = (
        CheckConstraint("last_event_seq >= 0", name="nonnegative_event_seq"),
        CheckConstraint("(kind='saved') = (saved_owner_id IS NOT NULL)", name="saved_owner"),
        Index(
            "uq_chats_saved_owner",
            "saved_owner_id",
            unique=True,
            postgresql_where=text("saved_owner_id IS NOT NULL"),
        ),
    )
    saved_owner_id: Mapped[UUID | None]

    id: Mapped[UUID] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_event_seq: Mapped[int] = mapped_column(BigInteger, server_default="0")
    title: Mapped[str | None] = mapped_column(String(100))
    description: Mapped[str | None] = mapped_column(String(1000))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)


class DirectChatRow(Base):
    __tablename__ = "direct_chats"
    __table_args__ = (
        CheckConstraint("first_account_id < second_account_id", name="ordered_pair"),
        UniqueConstraint("first_account_id", "second_account_id"),
    )

    # Reserve the unique pair before inserting the chat. The FK is checked at commit.
    chat_id: Mapped[UUID] = mapped_column(
        ForeignKey("chats.id", deferrable=True, initially="DEFERRED"), primary_key=True
    )
    first_account_id: Mapped[UUID] = mapped_column()
    second_account_id: Mapped[UUID] = mapped_column()


class MembershipRow(Base):
    __tablename__ = "memberships"
    __table_args__ = (
        UniqueConstraint("account_id", "chat_id"),
        CheckConstraint("last_read_seq >= 0", name="nonnegative_read_seq"),
        CheckConstraint("role IN ('owner','admin','member')", name="role"),
        CheckConstraint(
            "NOT (archived AND hidden) AND (pinned_at IS NULL OR NOT (archived OR hidden))",
            name="preferences",
        ),
        Index("uq_group_owner", "chat_id", unique=True, postgresql_where=text("role = 'owner'")),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    chat_id: Mapped[UUID] = mapped_column(ForeignKey("chats.id"), index=True)
    account_id: Mapped[UUID] = mapped_column()
    last_read_seq: Mapped[int] = mapped_column(BigInteger, server_default="0")
    opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    role: Mapped[Role] = mapped_column(String(8), server_default="member")
    pinned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    archived: Mapped[bool] = mapped_column(server_default="false")
    hidden: Mapped[bool] = mapped_column(server_default="false")
    muted: Mapped[bool] = mapped_column(server_default="false")


class ReadReceiptRow(Base):
    """Only the author and covered sequence boundaries survive the first read."""

    __tablename__ = "read_receipts"

    chat_id: Mapped[UUID] = mapped_column(
        ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True
    )
    sender_id: Mapped[UUID] = mapped_column(primary_key=True)
    spans: Mapped[list[Range[int]]] = mapped_column(INT8MULTIRANGE)


class MembershipHistoryRow(Base):
    """Exited group memberships cannot satisfy any active membership query."""

    __tablename__ = "membership_history"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    chat_id: Mapped[UUID] = mapped_column(ForeignKey("chats.id", ondelete="CASCADE"), index=True)
    account_id: Mapped[UUID] = mapped_column()
    role: Mapped[Role] = mapped_column(String(8))
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    left_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class BlockRow(Base):
    __tablename__ = "user_blocks"
    __table_args__ = (CheckConstraint("blocker_id <> blocked_id", name="distinct_users"),)

    blocker_id: Mapped[UUID] = mapped_column(primary_key=True)
    blocked_id: Mapped[UUID] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class GroupInviteRow(Base):
    __tablename__ = "group_invites"
    __table_args__ = (
        CheckConstraint("inviter_id <> recipient_id", name="distinct_users"),
        Index(
            "uq_pending_group_invite",
            "chat_id",
            "recipient_id",
            unique=True,
            postgresql_where=text("resolved_at IS NULL"),
        ),
        Index(None, "recipient_id", "expires_at"),
        Index(None, "inviter_id", "recipient_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    chat_id: Mapped[UUID] = mapped_column(ForeignKey("chats.id", ondelete="CASCADE"))
    inviter_id: Mapped[UUID] = mapped_column()
    recipient_id: Mapped[UUID] = mapped_column()
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    accepted_membership_id: Mapped[UUID | None]

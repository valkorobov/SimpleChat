from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from simplechat.shared.database import Base


class ChatRow(Base):
    __tablename__ = "chats"
    __table_args__ = (CheckConstraint("last_event_seq >= 0", name="nonnegative_event_seq"),)

    id: Mapped[UUID] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_event_seq: Mapped[int] = mapped_column(BigInteger, server_default="0")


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
    first_account_id: Mapped[UUID] = mapped_column(ForeignKey("accounts.id"))
    second_account_id: Mapped[UUID] = mapped_column(ForeignKey("accounts.id"))


class MembershipRow(Base):
    __tablename__ = "memberships"
    __table_args__ = (
        UniqueConstraint("account_id", "chat_id"),
        CheckConstraint("last_read_seq >= 0", name="nonnegative_read_seq"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    chat_id: Mapped[UUID] = mapped_column(ForeignKey("chats.id"), index=True)
    account_id: Mapped[UUID] = mapped_column(ForeignKey("accounts.id"))
    last_read_seq: Mapped[int] = mapped_column(BigInteger, server_default="0")
    opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

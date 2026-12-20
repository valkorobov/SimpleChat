from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, String, func
from sqlalchemy.orm import Mapped, mapped_column

from simplechat.shared.database import Base


class PresenceRow(Base):
    __tablename__ = "account_presence"

    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ConnectionRow(Base):
    __tablename__ = "presence_connections"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("account_presence.account_id", ondelete="CASCADE"), index=True
    )
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class ChatEventRow(Base):
    __tablename__ = "chat_events"
    __table_args__ = (
        CheckConstraint("seq > 0", name="sequence"),
        Index(None, "created_at", "chat_id", "seq"),
    )

    chat_id: Mapped[UUID] = mapped_column(ForeignKey("chats.id"), primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    kind: Mapped[str] = mapped_column(String(64))
    entity_id: Mapped[UUID]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ChatEventFloorRow(Base):
    __tablename__ = "chat_event_floors"
    __table_args__ = (CheckConstraint("floor > 0", name="positive_floor"),)

    chat_id: Mapped[UUID] = mapped_column(
        ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True
    )
    floor: Mapped[int] = mapped_column(BigInteger)

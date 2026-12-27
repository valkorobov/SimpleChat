from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, String, func, text
from sqlalchemy.orm import Mapped, mapped_column

from simplechat.shared.database import Base


class PresenceRow(Base):
    __tablename__ = "account_presence"

    account_id: Mapped[UUID] = mapped_column(primary_key=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ChatEventRow(Base):
    __tablename__ = "chat_events"
    __table_args__ = (
        CheckConstraint("seq > 0", name="sequence"),
        CheckConstraint(
            "(membership_action IS NULL AND subject_membership_id IS NULL) OR "
            "(kind = 'membership.changed' AND membership_action IS NOT NULL AND "
            "membership_action IN ('joined', 'removed') AND subject_membership_id IS NOT NULL)",
            name="membership",
        ),
        Index(None, "created_at", "chat_id", "seq"),
        Index(
            "ix_chat_events_joined",
            "chat_id",
            "entity_id",
            "seq",
            postgresql_where=text("membership_action = 'joined'"),
        ),
    )

    chat_id: Mapped[UUID] = mapped_column(ForeignKey("chats.id"), primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    kind: Mapped[str] = mapped_column(String(64))
    entity_id: Mapped[UUID]
    membership_action: Mapped[str | None] = mapped_column(String(8))
    subject_membership_id: Mapped[UUID | None]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ChatEventFloorRow(Base):
    __tablename__ = "chat_event_floors"
    __table_args__ = (CheckConstraint("floor > 0", name="positive_floor"),)

    chat_id: Mapped[UUID] = mapped_column(
        ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True
    )
    floor: Mapped[int] = mapped_column(BigInteger)

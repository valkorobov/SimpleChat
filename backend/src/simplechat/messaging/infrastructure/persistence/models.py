from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from simplechat.shared.database import Base


class MessageRow(Base):
    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint("sender_id", "client_message_id"),
        UniqueConstraint("chat_id", "created_seq"),
        CheckConstraint("created_seq > 0 AND updated_seq >= created_seq", name="sequence"),
        CheckConstraint("content_version >= 1", name="version"),
        CheckConstraint("octet_length(submission_digest) = 32", name="digest_length"),
        CheckConstraint(
            "kind = 'text' AND char_length(text) BETWEEN 1 AND 4096 "
            r"AND text ~ '\S' AND position(chr(13) in text) = 0",
            name="text_content",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    chat_id: Mapped[UUID] = mapped_column(ForeignKey("chats.id"))
    sender_id: Mapped[UUID] = mapped_column(ForeignKey("accounts.id"))
    client_message_id: Mapped[UUID]
    submission_digest: Mapped[bytes] = mapped_column(LargeBinary)
    kind: Mapped[str] = mapped_column(String(16))
    text: Mapped[str] = mapped_column(Text)
    created_seq: Mapped[int] = mapped_column(BigInteger)
    updated_seq: Mapped[int] = mapped_column(BigInteger)
    content_version: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

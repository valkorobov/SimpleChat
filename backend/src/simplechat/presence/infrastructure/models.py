from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime
from sqlalchemy.orm import Mapped, mapped_column

from simplechat.shared.database import Base


class PresenceRow(Base):
    __tablename__ = "account_presence"

    account_id: Mapped[UUID] = mapped_column(primary_key=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

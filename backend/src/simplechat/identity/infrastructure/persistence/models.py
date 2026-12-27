from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from simplechat.shared.database import Base


class AccountRow(Base):
    __tablename__ = "accounts"
    __table_args__ = (CheckConstraint("login ~ '^[a-z0-9_]{4,32}$'", name="login_format"),)

    id: Mapped[UUID] = mapped_column(primary_key=True)
    login: Mapped[str] = mapped_column(String(32), unique=True)
    password_hash: Mapped[str | None]
    security_version: Mapped[int] = mapped_column(server_default="1")
    totp_secret: Mapped[bytes | None]
    totp_step: Mapped[int | None]
    approval_required: Mapped[bool] = mapped_column(server_default="false")
    is_admin: Mapped[bool] = mapped_column(server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ProfileRow(Base):
    __tablename__ = "profiles"
    __table_args__ = (
        CheckConstraint("username ~ '^[a-z0-9_]{4,32}$'", name="username_format"),
        CheckConstraint("char_length(display_name) BETWEEN 1 AND 80", name="name_length"),
        CheckConstraint("profile_version > 0", name="positive_version"),
    )

    account_id: Mapped[UUID] = mapped_column(ForeignKey("accounts.id"), primary_key=True)
    username: Mapped[str] = mapped_column(String(32), unique=True)
    display_name: Mapped[str] = mapped_column(String(80))
    profile_version: Mapped[int] = mapped_column(BigInteger, server_default="1")


class InviteRow(Base):
    __tablename__ = "invites"
    __table_args__ = (
        CheckConstraint("max_uses > 0 AND uses BETWEEN 0 AND max_uses", name="uses_range"),
        CheckConstraint("expires_at > created_at", name="expiration"),
        CheckConstraint("octet_length(code_hash) = 32", name="code_hash_length"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    issuer_id: Mapped[UUID] = mapped_column(ForeignKey("accounts.id"), index=True)
    code_hash: Mapped[bytes] = mapped_column(unique=True)
    max_uses: Mapped[int]
    uses: Mapped[int] = mapped_column(server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class InviteRedemptionRow(Base):
    __tablename__ = "invite_redemptions"

    account_id: Mapped[UUID] = mapped_column(ForeignKey("accounts.id"), primary_key=True)
    invite_id: Mapped[UUID] = mapped_column(ForeignKey("invites.id"), index=True)
    redeemed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

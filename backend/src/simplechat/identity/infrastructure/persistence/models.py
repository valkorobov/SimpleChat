from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, String, text
from sqlalchemy.dialects.postgresql import JSONB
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
    bio: Mapped[str | None] = mapped_column(String(160))
    username_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    profile_version: Mapped[int] = mapped_column(BigInteger, server_default="1")


class UsernameClaimRow(Base):
    __tablename__ = "username_claims"
    __table_args__ = (
        CheckConstraint("username ~ '^[a-z0-9_]{4,32}$'", name="username_format"),
        Index(
            "uq_username_claims_active",
            "account_id",
            unique=True,
            postgresql_where=text("available_at IS NULL"),
        ),
        Index(
            "ix_username_claims_expiry",
            "available_at",
            postgresql_where=text("available_at IS NOT NULL"),
        ),
    )

    username: Mapped[str] = mapped_column(String(32), primary_key=True)
    account_id: Mapped[UUID] = mapped_column(ForeignKey("accounts.id"))
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class UsernameHistoryRow(Base):
    __tablename__ = "username_history"
    __table_args__ = (
        CheckConstraint("username ~ '^[a-z0-9_]{4,32}$'", name="username_format"),
        CheckConstraint("ended_at >= started_at", name="valid_period"),
        Index(
            "uq_username_history_active",
            "account_id",
            unique=True,
            postgresql_where=text("ended_at IS NULL"),
        ),
        Index(
            "uq_username_history_name",
            "username",
            unique=True,
            postgresql_where=text("ended_at IS NULL"),
        ),
        Index(
            "ix_username_history_expiry",
            "ended_at",
            postgresql_where=text("ended_at IS NOT NULL"),
        ),
    )

    account_id: Mapped[UUID] = mapped_column(ForeignKey("accounts.id"), primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    username: Mapped[str] = mapped_column(String(32), primary_key=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class InviteRow(Base):
    __tablename__ = "invites"
    __table_args__ = (
        Index(
            "uq_invites_request",
            "issuer_id",
            "request_id",
            unique=True,
            postgresql_where=text("request_id IS NOT NULL"),
        ),
        Index(
            "ix_invites_active",
            "issuer_id",
            "expires_at",
            postgresql_where=text("revoked_at IS NULL AND uses < max_uses"),
        ),
        Index("ix_invites_history", "created_at", "id"),
        Index("ix_invites_by_issuer", "issuer_id", "created_at", "id"),
        CheckConstraint("max_uses > 0 AND uses BETWEEN 0 AND max_uses", name="uses_range"),
        CheckConstraint("expires_at > created_at", name="expiration"),
        CheckConstraint("octet_length(code_hash) = 32", name="code_hash_length"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    issuer_id: Mapped[UUID] = mapped_column(ForeignKey("accounts.id"), index=True)
    request_id: Mapped[UUID | None]
    code_hash: Mapped[bytes] = mapped_column(unique=True)
    max_uses: Mapped[int]
    uses: Mapped[int] = mapped_column(server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class InviteRedemptionRow(Base):
    __tablename__ = "invite_redemptions"
    __table_args__ = (
        Index("ix_invite_redemptions_history", "invite_id", "redeemed_at", "account_id"),
    )

    account_id: Mapped[UUID] = mapped_column(ForeignKey("accounts.id"), primary_key=True)
    invite_id: Mapped[UUID] = mapped_column(ForeignKey("invites.id"), index=True)
    redeemed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class InvitePolicyRow(Base):
    __tablename__ = "invite_policy"
    __table_args__ = (
        CheckConstraint("id = 1", name="singleton"),
        CheckConstraint("version > 0", name="positive_version"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False, server_default="1")
    issuance_enabled: Mapped[bool] = mapped_column(server_default="true")
    version: Mapped[int] = mapped_column(BigInteger, server_default="1")


class InviteGrantRow(Base):
    __tablename__ = "invite_grants"
    __table_args__ = (
        Index("ix_invite_grants_history", "updated_at", "account_id"),
        CheckConstraint("quota >= 0", name="nonnegative_quota"),
        CheckConstraint("used BETWEEN 0 AND quota", name="used_range"),
        CheckConstraint("version > 0", name="positive_version"),
    )

    account_id: Mapped[UUID] = mapped_column(ForeignKey("accounts.id"), primary_key=True)
    enabled: Mapped[bool]
    quota: Mapped[int]
    used: Mapped[int] = mapped_column(server_default="0")
    version: Mapped[int] = mapped_column(BigInteger, server_default="1")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class InviteAuditRow(Base):
    __tablename__ = "invite_audit"
    __table_args__ = (Index("ix_invite_audit_history", "created_at", "id"),)

    id: Mapped[UUID] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    actor_id: Mapped[UUID | None] = mapped_column(ForeignKey("accounts.id"))
    target_id: Mapped[UUID | None] = mapped_column(ForeignKey("accounts.id"))
    invite_id: Mapped[UUID | None] = mapped_column(ForeignKey("invites.id"))
    action: Mapped[str] = mapped_column(String(32))
    details: Mapped[dict[str, object]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))

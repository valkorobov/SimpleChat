"""Pending and active recovery codes, trusted contacts and scoped recovery grants."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "recovery_codes",
        sa.Column("batch_id", sa.Uuid, primary_key=True),
        sa.Column(
            "account_id",
            sa.Uuid,
            sa.ForeignKey("accounts.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("hashes", ARRAY(sa.LargeBinary), nullable=False),
        sa.Column("issued_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("session_id", sa.Uuid),
        sa.Column("version", sa.Integer),
    )
    op.create_index(
        "uq_confirmed_codes",
        "recovery_codes",
        ["account_id"],
        unique=True,
        postgresql_where=sa.text("session_id IS NULL"),
    )
    op.create_table(
        "recovery_contacts",
        sa.Column(
            "owner", sa.Uuid, sa.ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column(
            "contact",
            sa.Uuid,
            sa.ForeignKey("accounts.id", ondelete="CASCADE"),
            primary_key=True,
            index=True,
        ),
        sa.Column("accepted", sa.Boolean, nullable=False),
    )
    op.create_table(
        "recovery_requests",
        sa.Column("request_id", sa.Uuid, primary_key=True),
        sa.Column(
            "account_id",
            sa.Uuid,
            sa.ForeignKey("accounts.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("purpose", sa.String(12), nullable=False),
        sa.Column("method", sa.String(12), nullable=False),
        sa.Column("phrase", sa.String, nullable=False),
        sa.Column("public_key", sa.LargeBinary, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False, index=True),
        sa.Column("contacts", ARRAY(sa.Uuid), nullable=False),
        sa.Column("voters", ARRAY(sa.Uuid), nullable=False),
        sa.Column("ready_at", sa.DateTime(timezone=True)),
        sa.Column("session_hash", sa.LargeBinary),
        sa.Column("session_until", sa.DateTime(timezone=True)),
        sa.Column("totp", sa.LargeBinary),
        sa.Column("hashes", ARRAY(sa.LargeBinary), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("recovery_requests")
    op.drop_table("recovery_contacts")
    op.drop_table("recovery_codes")

"""Device display information and temporary restrictions on new logins.

Revision ID: 0003
Revises: 0002
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("sessions", sa.Column("device_name", sa.String(80)))
    op.add_column("sessions", sa.Column("os", sa.String(64)))
    op.add_column("sessions", sa.Column("version", sa.String(32)))
    op.add_column("sessions", sa.Column("ip", sa.String(45)))
    op.add_column("sessions", sa.Column("region", sa.String(80)))
    op.add_column("sessions", sa.Column("restricted_until", sa.DateTime(timezone=True)))
    # Existing rows do not say how the device authenticated. Never restart
    # the waiting period at migration time or infer trust from a client label.
    op.execute(
        """
        UPDATE sessions
        SET device_name = CASE client WHEN 'ios' THEN 'iPhone' ELSE 'Браузер' END,
            restricted_until = created_at + INTERVAL '24 hours'
        """
    )
    op.alter_column("sessions", "device_name", nullable=False)
    op.create_index(
        "ix_sessions_network_activity",
        "sessions",
        ["last_user_activity_at"],
        postgresql_where=sa.text("ip IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_sessions_network_activity", table_name="sessions")
    for column in ("restricted_until", "region", "ip", "version", "os", "device_name"):
        op.drop_column("sessions", column)

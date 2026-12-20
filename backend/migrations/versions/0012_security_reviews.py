"""security_reviews

Revision ID: 0012
Revises: 0011
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "protection_operations",
        sa.Column("completed", sa.Boolean(), server_default="false", nullable=False),
    )
    op.add_column(
        "protection_operations",
        sa.Column("checks", sa.Integer(), server_default="0", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("protection_operations", "checks")
    op.drop_column("protection_operations", "completed")

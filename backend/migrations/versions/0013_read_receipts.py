"""First read by another account, visible only to the sender.

Revision ID: 0013
Revises: 0012
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Existing cursors were private and include the initial position on joining a group.
    # Only future advances produce receipts.
    op.create_table(
        "read_receipts",
        sa.Column(
            "chat_id", sa.Uuid(), sa.ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("sender_id", sa.Uuid(), sa.ForeignKey("accounts.id"), primary_key=True),
        sa.Column("spans", postgresql.INT8MULTIRANGE(), nullable=False),
    )
    op.create_index(
        "ix_messages_chat_sender_seq", "messages", ["chat_id", "sender_id", "created_seq"]
    )


def downgrade() -> None:
    op.drop_index("ix_messages_chat_sender_seq", table_name="messages")
    op.drop_table("read_receipts")

"""Track the last pruned event independently of the chat and message history.

Revision ID: 0002
Revises: 0001
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "chat_event_floors",
        sa.Column("chat_id", sa.Uuid(), nullable=False),
        sa.Column("floor", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("floor > 0", name=op.f("ck_chat_event_floors_positive_floor")),
        sa.ForeignKeyConstraint(
            ["chat_id"],
            ["chats.id"],
            name=op.f("fk_chat_event_floors_chat_id_chats"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("chat_id", name=op.f("pk_chat_event_floors")),
    )
    op.create_index(
        op.f("ix_chat_events_created_at_chat_id_seq"),
        "chat_events",
        ["created_at", "chat_id", "seq"],
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_chat_events_created_at_chat_id_seq"), table_name="chat_events")
    op.drop_table("chat_event_floors")

"""Versioned message actions. Preserve each original idempotency digest."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

TEXT = (
    "kind = 'text' AND char_length(text) BETWEEN 1 AND 4096 "
    r"AND text ~ '\S' AND position(chr(13) in text) = 0"
)


def upgrade() -> None:
    op.add_column("messages", sa.Column("edited_at", sa.DateTime(timezone=True)))
    op.add_column("messages", sa.Column("deleted_at", sa.DateTime(timezone=True)))
    op.add_column("messages", sa.Column("deleted_by", sa.Uuid()))
    op.add_column("messages", sa.Column("deleted_membership_id", sa.Uuid()))
    op.add_column("messages", sa.Column("mentions", JSONB(), server_default="[]", nullable=False))
    op.drop_constraint(op.f("ck_messages_text_content"), "messages", type_="check")
    op.create_check_constraint(
        op.f("ck_messages_text_content"),
        "messages",
        f"(deleted_at IS NULL AND {TEXT}) OR (deleted_at IS NOT NULL AND text = '' AND mentions = '[]'::jsonb)",
    )
    op.create_table(
        "message_reactions",
        sa.Column(
            "message_id",
            sa.Uuid(),
            sa.ForeignKey("messages.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("account_id", sa.Uuid(), sa.ForeignKey("accounts.id"), primary_key=True),
        sa.Column("emoji_id", sa.String(12), primary_key=True),
        sa.CheckConstraint(
            "emoji_id IN ('like','heart','laugh','wow','sad','fire','clap','thanks')",
            name=op.f("ck_message_reactions_emoji"),
        ),
    )


def downgrade() -> None:
    op.drop_table("message_reactions")
    op.drop_constraint(op.f("ck_messages_text_content"), "messages", type_="check")
    # Keep deletion irreversible, even when rolling back to a text-only client.
    op.execute("UPDATE messages SET text='Сообщение удалено' WHERE deleted_at IS NOT NULL")
    op.create_check_constraint(op.f("ck_messages_text_content"), "messages", TEXT)
    for name in ("mentions", "edited_at", "deleted_at", "deleted_by", "deleted_membership_id"):
        op.drop_column("messages", name)

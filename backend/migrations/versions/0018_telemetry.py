"""Keep a W3C trace parent with each deferred operation, including SQL triggers."""

import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"


def upgrade() -> None:
    for table in ("service_outbox", "media_jobs", "push_jobs"):
        op.add_column(
            table,
            sa.Column(
                "traceparent",
                sa.String(55),
                server_default=sa.text("nullif(current_setting('simplechat.traceparent',true),'')"),
            ),
        )


def downgrade() -> None:
    for table in ("service_outbox", "media_jobs", "push_jobs"):
        op.drop_column(table, "traceparent")

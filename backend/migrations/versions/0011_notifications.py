"""Transactional iOS notification outbox and revocable device registrations."""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "push_devices",
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column("account_id", sa.Uuid, sa.ForeignKey("accounts.id"), nullable=False, index=True),
        sa.Column(
            "session_id",
            sa.Uuid,
            sa.ForeignKey("sessions.id", ondelete="CASCADE"),
            unique=True,
            nullable=False,
        ),
        sa.Column("digest", sa.LargeBinary, nullable=False, unique=True),
        sa.Column("ciphertext", sa.LargeBinary, nullable=False),
        sa.Column(
            "registered_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
    )
    op.create_table(
        "push_jobs",
        sa.Column("id", sa.Uuid, primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column(
            "device_id",
            sa.Uuid,
            sa.ForeignKey("push_devices.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("message_id", sa.Uuid),
        sa.Column("membership_id", sa.Uuid),
        sa.Column("event_id", sa.BigInteger),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "available_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("lease", sa.Uuid),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("failed_at", sa.DateTime(timezone=True)),
        sa.Column("last_error", sa.String),
        sa.UniqueConstraint("device_id", "message_id"),
        sa.UniqueConstraint("device_id", "event_id"),
        sa.CheckConstraint(
            "(message_id IS NOT NULL AND membership_id IS NOT NULL AND event_id IS NULL) OR (message_id IS NULL AND membership_id IS NULL AND event_id IS NOT NULL)",
            name="target",
        ),
    )
    op.create_index(
        "ix_push_jobs_ready",
        "push_jobs",
        ["available_at"],
        postgresql_where=sa.text("failed_at IS NULL"),
    )
    op.create_index("ix_push_jobs_created_at", "push_jobs", ["created_at"])
    # Take key-share locks before inserting references. Concurrent device removal
    # either wins or cascades the new work, without aborting the chat transaction.
    op.execute("""
        CREATE FUNCTION queue_message_push() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM push_devices) THEN RETURN NULL; END IF;
            INSERT INTO push_jobs(device_id, message_id, membership_id)
            SELECT d.id, NEW.id, m.id FROM memberships m
            JOIN push_devices d ON d.account_id=m.account_id
            WHERE m.chat_id=NEW.chat_id AND m.account_id<>NEW.sender_id AND NOT m.muted
            ORDER BY d.id FOR KEY SHARE OF d;
            RETURN NULL;
        END; $$
    """)
    op.execute("""
        CREATE TRIGGER push_new_message AFTER INSERT ON messages
        FOR EACH ROW WHEN (NEW.deleted_at IS NULL) EXECUTE FUNCTION queue_message_push()
    """)
    op.execute("""
        CREATE FUNCTION queue_security_push() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO push_jobs(device_id, event_id)
            SELECT d.id, NEW.id FROM push_devices d WHERE d.account_id=NEW.account_id
            ORDER BY d.id FOR KEY SHARE OF d;
            RETURN NULL;
        END; $$
    """)
    op.execute("""
        CREATE TRIGGER push_security_event AFTER INSERT ON security_events
        FOR EACH ROW WHEN (NEW.important AND NOT NEW.superseded)
        EXECUTE FUNCTION queue_security_push()
    """)
    op.execute("""
        CREATE FUNCTION unbind_push_device() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            DELETE FROM push_devices WHERE session_id=NEW.id;
            RETURN NULL;
        END; $$
    """)
    op.execute("""
        CREATE TRIGGER push_revoke_session AFTER UPDATE OF revoked_at ON sessions
        FOR EACH ROW WHEN (NEW.revoked_at IS NOT NULL) EXECUTE FUNCTION unbind_push_device()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER push_revoke_session ON sessions")
    op.execute("DROP FUNCTION unbind_push_device()")
    op.execute("DROP TRIGGER push_security_event ON security_events")
    op.execute("DROP FUNCTION queue_security_push()")
    op.execute("DROP TRIGGER push_new_message ON messages")
    op.execute("DROP FUNCTION queue_message_push()")
    op.drop_table("push_jobs")
    op.drop_table("push_devices")

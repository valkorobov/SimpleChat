"""Transactional service mailboxes and Chat's public profile projection."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0015"
down_revision = "0014"


def upgrade() -> None:
    op.create_table(
        "service_outbox",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "owner", sa.String(), server_default=sa.text("current_user"), nullable=False, index=True
        ),
        sa.Column(
            "event_id",
            sa.Uuid(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
            unique=True,
        ),
        sa.Column("topic", sa.String(), nullable=False),
        sa.Column("key", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
    )
    op.create_table(
        "service_inbox",
        sa.Column("consumer", sa.String(), primary_key=True),
        sa.Column("event_id", sa.Uuid(), primary_key=True),
        sa.Column("owner", sa.String(), server_default=sa.text("current_user"), nullable=False),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    for table in ("service_outbox", "service_inbox"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY per_service ON {table} USING (owner = current_user) WITH CHECK (owner = current_user)"
        )
    op.create_table(
        "chat_profiles",
        sa.Column("account_id", sa.Uuid(), primary_key=True),
        sa.Column("username", sa.String(32), nullable=False),
        sa.Column("display_name", sa.String(80), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.execute("""INSERT INTO chat_profiles (account_id, username, display_name, updated_at)
        SELECT account_id, username, display_name, clock_timestamp() FROM profiles""")
    op.execute("""
        CREATE FUNCTION sc_identity_event() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF current_setting('simplechat.service', true) = 'identity' THEN
                IF TG_TABLE_NAME = 'profiles' THEN
                    INSERT INTO service_outbox(topic, key, kind, payload)
                    VALUES ('identity.events.v1', NEW.account_id, 'profile.changed',
                        jsonb_build_object('username', NEW.username, 'display_name', NEW.display_name));
                ELSIF NEW.revoked_at IS NOT NULL AND OLD.revoked_at IS NULL THEN
                    INSERT INTO service_outbox(topic, key, kind, payload)
                    VALUES ('identity.events.v1', NEW.account_id, 'session.revoked',
                        jsonb_build_object('session_id', NEW.id));
                END IF;
            END IF;
            RETURN NEW;
        END $$""")
    op.execute("""CREATE TRIGGER sc_profile_event AFTER INSERT OR UPDATE ON profiles
        FOR EACH ROW EXECUTE FUNCTION sc_identity_event()""")
    op.execute("""CREATE TRIGGER sc_session_event AFTER UPDATE OF revoked_at ON sessions
        FOR EACH ROW EXECUTE FUNCTION sc_identity_event()""")


def downgrade() -> None:
    op.execute("DROP TRIGGER sc_session_event ON sessions")
    op.execute("DROP TRIGGER sc_profile_event ON profiles")
    op.execute("DROP FUNCTION sc_identity_event()")
    op.drop_table("chat_profiles")
    op.drop_table("service_inbox")
    op.drop_table("service_outbox")

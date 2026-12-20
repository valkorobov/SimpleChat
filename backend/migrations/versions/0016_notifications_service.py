"""Transfer push scheduling to Kafka when the writer is a split service.

The original 0011 functions remain available for the single-process API. For
each write exactly one trigger can run, including when rolling a service back.
"""

import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def _legacy_triggers(*, split: bool) -> None:
    chat = (
        "AND current_setting('simplechat.service', true) IS DISTINCT FROM 'chat'" if split else ""
    )
    identity = (
        "AND current_setting('simplechat.service', true) IS DISTINCT FROM 'identity'"
        if split
        else ""
    )
    op.execute(f"""
        CREATE OR REPLACE TRIGGER push_new_message AFTER INSERT ON messages
        FOR EACH ROW WHEN (NEW.deleted_at IS NULL {chat})
        EXECUTE FUNCTION queue_message_push()
    """)
    op.execute(f"""
        CREATE OR REPLACE TRIGGER push_security_event AFTER INSERT ON security_events
        FOR EACH ROW WHEN (NEW.important AND NOT NEW.superseded {identity})
        EXECUTE FUNCTION queue_security_push()
    """)
    op.execute(f"""
        CREATE OR REPLACE TRIGGER push_revoke_session AFTER UPDATE OF revoked_at ON sessions
        FOR EACH ROW WHEN (NEW.revoked_at IS NOT NULL {identity})
        EXECUTE FUNCTION unbind_push_device()
    """)


def upgrade() -> None:
    # A retry of the same token changes registered_at (protecting against
    # stale APNs responses), but must not exclude this device from old events.
    op.add_column(
        "push_devices",
        sa.Column(
            "bound_at", sa.DateTime(timezone=True), server_default=sa.text("clock_timestamp()")
        ),
    )
    op.execute("UPDATE push_devices SET bound_at = registered_at")
    op.alter_column("push_devices", "bound_at", nullable=False)
    op.drop_constraint("fk_push_devices_session_id_sessions", "push_devices", type_="foreignkey")
    op.drop_constraint("fk_push_devices_account_id_accounts", "push_devices", type_="foreignkey")
    _legacy_triggers(split=True)
    op.execute("""
        CREATE FUNCTION schedule_message_push() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO service_outbox(topic, key, kind, payload)
            SELECT 'notification.commands.v1', m.account_id, 'push.message',
                   jsonb_build_object('message_id', NEW.id, 'membership_id', m.id)
            FROM memberships m
            WHERE m.chat_id=NEW.chat_id AND m.account_id<>NEW.sender_id AND NOT m.muted;
            RETURN NULL;
        END; $$
    """)
    op.execute("""
        CREATE TRIGGER schedule_new_message AFTER INSERT ON messages
        FOR EACH ROW WHEN (NEW.deleted_at IS NULL AND current_setting('simplechat.service', true)='chat')
        EXECUTE FUNCTION schedule_message_push()
    """)
    op.execute("""
        CREATE FUNCTION schedule_security_push() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO service_outbox(topic, key, kind, payload)
            VALUES ('notification.commands.v1', NEW.account_id, 'push.security',
                    jsonb_build_object('security_event_id', NEW.id));
            RETURN NULL;
        END; $$
    """)
    op.execute("""
        CREATE TRIGGER schedule_security_event AFTER INSERT ON security_events
        FOR EACH ROW WHEN (
            NEW.important AND NOT NEW.superseded AND current_setting('simplechat.service', true)='identity'
        ) EXECUTE FUNCTION schedule_security_push()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER schedule_security_event ON security_events")
    op.execute("DROP FUNCTION schedule_security_push()")
    op.execute("DROP TRIGGER schedule_new_message ON messages")
    op.execute("DROP FUNCTION schedule_message_push()")
    _legacy_triggers(split=False)
    op.execute("""
        DELETE FROM push_devices d WHERE NOT EXISTS (
            SELECT 1 FROM sessions s WHERE s.id=d.session_id AND s.account_id=d.account_id
        )
    """)
    op.create_foreign_key(None, "push_devices", "accounts", ["account_id"], ["id"])
    op.create_foreign_key(
        None, "push_devices", "sessions", ["session_id"], ["id"], ondelete="CASCADE"
    )
    op.drop_column("push_devices", "bound_at")

"""Keep attachment rights in Chat. Transfer object processing to Media."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "media_jobs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True)),
        sa.Column("lease", sa.Uuid()),
    )
    op.create_index(
        "ix_media_jobs_due",
        "media_jobs",
        ["available_at"],
        postgresql_where=sa.text("available_at IS NOT NULL"),
    )
    # Covers completion, cancellation, avatar replacement, message deletion and
    # bulk expiry during group closure. A rollback also rolls back the command.
    # Send only the validated suffix needed to choose a decoder, never a filename.
    op.execute("""
        CREATE FUNCTION schedule_media_job() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            action text;
            args jsonb;
            drop_private boolean;
            drop_input boolean;
        BEGIN
            IF NEW.status='processing' THEN
                action := 'media.process';
                args := jsonb_build_object(
                    'kind', NEW.kind, 'mime', NEW.mime, 'size', NEW.size,
                    'suffix', CASE WHEN NEW.kind='file' THEN '' ELSE
                        coalesce(substring(lower(NEW.name)
                          from '^.+([.](jpg|jpeg|png|webp|heic|heif|mp4|mov))$'), '') END
                );
            ELSE
                drop_private := NOT NEW.removed AND NEW.status IN ('expired','cancelled','rejected');
                drop_input := NOT NEW.input_removed AND NEW.status <> 'pending'
                    AND NEW.created_at <= now() - interval '11 minutes';
                IF NOT drop_private AND NOT drop_input THEN RETURN NEW; END IF;
                action := 'media.delete';
                args := jsonb_build_object('private', drop_private, 'incoming', drop_input);
            END IF;
            INSERT INTO service_outbox(topic, key, kind, payload)
            VALUES ('media.commands.v1', NEW.id, action,
                    args || jsonb_build_object('upload_id', NEW.upload_id));
            NEW.available_at := now() + interval '30 minutes';
            RETURN NEW;
        END; $$
    """)
    op.execute("""
        CREATE TRIGGER media_job_on_status BEFORE UPDATE OF status ON media_assets
        FOR EACH ROW WHEN (current_setting('simplechat.service', true)='chat')
        EXECUTE FUNCTION schedule_media_job()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER media_job_on_status ON media_assets")
    op.execute("DROP FUNCTION schedule_media_job()")
    op.drop_table("media_jobs")

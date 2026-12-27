ALTER TABLE messages
    ADD COLUMN forward_author text,
    ADD COLUMN origin_chat uuid,
    ADD COLUMN origin_message uuid,
    ADD COLUMN origin_title text,
    ADD CONSTRAINT ck_forward_origin CHECK (
        (origin_chat IS NULL AND origin_message IS NULL AND origin_title IS NULL)
        OR (forward_author IS NOT NULL AND origin_chat IS NOT NULL AND origin_message IS NOT NULL AND origin_title IS NOT NULL)
    );

ALTER TABLE media_assets
    ADD COLUMN forward_key uuid,
    ADD COLUMN forward_digest bytea,
    ADD COLUMN copy_from uuid;
CREATE UNIQUE INDEX uq_asset_forward ON media_assets(owner_id, forward_key) WHERE forward_key IS NOT NULL;

CREATE OR REPLACE FUNCTION schedule_media_job() RETURNS trigger
    LANGUAGE plpgsql
    AS $_$
        DECLARE
            action text;
            args jsonb;
            drop_private boolean;
            drop_input boolean;
        BEGIN
            IF NEW.status='processing' AND NEW.copy_from IS NOT NULL THEN
                action := 'media.copy';
                args := jsonb_build_object('source_id', NEW.copy_from, 'preview', NEW.has_preview,
                                           'size', NEW.content_size);
            ELSIF NEW.status='processing' THEN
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
        END; $_$;

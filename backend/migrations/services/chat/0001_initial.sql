-- Chat schema at the 0018 cutover. Local constraints and triggers only.

CREATE FUNCTION schedule_media_job() RETURNS trigger
    LANGUAGE plpgsql
    AS $_$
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
        END; $_$;

CREATE FUNCTION schedule_message_push() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
        BEGIN
            INSERT INTO service_outbox(topic, key, kind, payload)
            SELECT 'notification.commands.v1', m.account_id, 'push.message',
                   jsonb_build_object('message_id', NEW.id, 'membership_id', m.id)
            FROM memberships m
            WHERE m.chat_id=NEW.chat_id AND m.account_id<>NEW.sender_id AND NOT m.muted;
            RETURN NULL;
        END; $$;

CREATE TABLE chat_event_floors (
    chat_id uuid NOT NULL,
    floor bigint NOT NULL,
    CONSTRAINT ck_chat_event_floors_positive_floor CHECK ((floor > 0))
);

CREATE TABLE chat_events (
    chat_id uuid NOT NULL,
    seq bigint NOT NULL,
    kind varchar(64) NOT NULL,
    entity_id uuid NOT NULL,
    created_at timestamptz DEFAULT now() NOT NULL,
    CONSTRAINT ck_chat_events_sequence CHECK ((seq > 0))
);

CREATE TABLE chat_profiles (
    account_id uuid NOT NULL,
    username varchar(32) NOT NULL,
    display_name varchar(80) NOT NULL,
    updated_at timestamptz NOT NULL
);

CREATE TABLE chats (
    id uuid NOT NULL,
    kind varchar(16) NOT NULL,
    created_at timestamptz NOT NULL,
    last_event_seq bigint DEFAULT '0'::bigint NOT NULL,
    title varchar(100),
    description varchar(1000),
    closed_at timestamptz,
    CONSTRAINT ck_chats_nonnegative_event_seq CHECK ((last_event_seq >= 0))
);

CREATE TABLE direct_chats (
    chat_id uuid NOT NULL,
    first_account_id uuid NOT NULL,
    second_account_id uuid NOT NULL,
    CONSTRAINT ck_direct_chats_ordered_pair CHECK ((first_account_id < second_account_id))
);

CREATE TABLE group_invites (
    id uuid NOT NULL,
    chat_id uuid NOT NULL,
    inviter_id uuid NOT NULL,
    recipient_id uuid NOT NULL,
    expires_at timestamptz NOT NULL,
    resolved_at timestamptz,
    accepted_membership_id uuid,
    CONSTRAINT ck_group_invites_distinct_users CHECK ((inviter_id <> recipient_id))
);

CREATE TABLE media_assets (
    id uuid NOT NULL,
    upload_id uuid NOT NULL,
    owner_id uuid NOT NULL,
    chat_id uuid,
    membership_id uuid,
    message_id uuid,
    name varchar(255) NOT NULL,
    kind varchar(12) NOT NULL,
    size integer NOT NULL,
    mime varchar(128) NOT NULL,
    status varchar(12) NOT NULL,
    reason varchar(100),
    created_at timestamptz NOT NULL,
    available_at timestamptz NOT NULL,
    lease uuid,
    digest varchar(64),
    content_type varchar(128),
    content_size integer,
    has_preview boolean NOT NULL,
    width integer,
    height integer,
    duration double precision,
    input_removed boolean NOT NULL,
    removed boolean NOT NULL,
    CONSTRAINT ck_media_assets_size CHECK (((size > 0) AND (size <= 104857600))),
    CONSTRAINT ck_media_assets_status CHECK (((status)::text = ANY ((ARRAY['pending'::varchar, 'processing'::varchar, 'ready'::varchar, 'attached'::varchar, 'rejected'::varchar, 'cancelled'::varchar, 'expired'::varchar])::text[])))
);

CREATE TABLE membership_history (
    id uuid NOT NULL,
    chat_id uuid NOT NULL,
    account_id uuid NOT NULL,
    role varchar(8) NOT NULL,
    joined_at timestamptz NOT NULL,
    left_at timestamptz NOT NULL
);

CREATE TABLE memberships (
    id uuid NOT NULL,
    chat_id uuid NOT NULL,
    account_id uuid NOT NULL,
    last_read_seq bigint DEFAULT '0'::bigint NOT NULL,
    opened_at timestamptz,
    role varchar(8) DEFAULT 'member'::varchar NOT NULL,
    pinned_at timestamptz,
    archived boolean DEFAULT false NOT NULL,
    hidden boolean DEFAULT false NOT NULL,
    muted boolean DEFAULT false NOT NULL,
    CONSTRAINT ck_memberships_nonnegative_read_seq CHECK ((last_read_seq >= 0)),
    CONSTRAINT ck_memberships_preferences CHECK (((NOT (archived AND hidden)) AND ((pinned_at IS NULL) OR (NOT (archived OR hidden))))),
    CONSTRAINT ck_memberships_role CHECK (((role)::text = ANY ((ARRAY['owner'::varchar, 'admin'::varchar, 'member'::varchar])::text[])))
);

CREATE TABLE message_reactions (
    message_id uuid NOT NULL,
    account_id uuid NOT NULL,
    emoji_id varchar(12) NOT NULL,
    CONSTRAINT ck_message_reactions_emoji CHECK (((emoji_id)::text = ANY ((ARRAY['like'::varchar, 'heart'::varchar, 'laugh'::varchar, 'wow'::varchar, 'sad'::varchar, 'fire'::varchar, 'clap'::varchar, 'thanks'::varchar])::text[])))
);

CREATE TABLE messages (
    id uuid NOT NULL,
    chat_id uuid NOT NULL,
    sender_id uuid NOT NULL,
    client_message_id uuid NOT NULL,
    submission_digest bytea NOT NULL,
    kind varchar(16) NOT NULL,
    text text NOT NULL,
    created_seq bigint NOT NULL,
    updated_seq bigint NOT NULL,
    content_version integer NOT NULL,
    created_at timestamptz NOT NULL,
    edited_at timestamptz,
    deleted_at timestamptz,
    deleted_by uuid,
    deleted_membership_id uuid,
    mentions jsonb DEFAULT '[]'::jsonb NOT NULL,
    asset_id uuid,
    sticker_id varchar(40),
    CONSTRAINT ck_messages_digest_length CHECK ((octet_length(submission_digest) = 32)),
    CONSTRAINT ck_messages_sequence CHECK (((created_seq > 0) AND (updated_seq >= created_seq))),
    CONSTRAINT ck_messages_text_content CHECK ((((deleted_at IS NULL) AND ((((kind)::text = 'text'::text) AND (asset_id IS NULL) AND (sticker_id IS NULL) AND ((char_length(text) >= 1) AND (char_length(text) <= 4096)) AND (text ~ '\S'::text)) OR (((kind)::text = ANY ((ARRAY['photo'::varchar, 'video'::varchar, 'file'::varchar])::text[])) AND (asset_id IS NOT NULL) AND (sticker_id IS NULL) AND (char_length(text) <= 1024)) OR (((kind)::text = 'sticker'::text) AND (asset_id IS NULL) AND (sticker_id IS NOT NULL) AND (text = ''::text))) AND (POSITION((chr(13)) IN (text)) = 0)) OR ((deleted_at IS NOT NULL) AND (text = ''::text) AND (asset_id IS NULL) AND (sticker_id IS NULL) AND (mentions = '[]'::jsonb)))),
    CONSTRAINT ck_messages_version CHECK ((content_version >= 1))
);

CREATE TABLE read_receipts (
    chat_id uuid NOT NULL,
    sender_id uuid NOT NULL,
    spans int8multirange NOT NULL
);

CREATE TABLE service_inbox (
    consumer varchar NOT NULL,
    event_id uuid NOT NULL,
    owner varchar DEFAULT CURRENT_USER NOT NULL,
    received_at timestamptz DEFAULT now() NOT NULL
);

CREATE TABLE service_outbox (
    id bigint NOT NULL,
    owner varchar DEFAULT CURRENT_USER NOT NULL,
    event_id uuid DEFAULT gen_random_uuid() NOT NULL,
    topic varchar NOT NULL,
    key uuid NOT NULL,
    kind varchar NOT NULL,
    payload jsonb NOT NULL,
    created_at timestamptz DEFAULT clock_timestamp() NOT NULL,
    traceparent varchar(55) DEFAULT NULLIF(current_setting('simplechat.traceparent'::text, true), ''::text)
);

ALTER TABLE service_outbox ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY (
    SEQUENCE NAME service_outbox_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE user_blocks (
    blocker_id uuid NOT NULL,
    blocked_id uuid NOT NULL,
    created_at timestamptz NOT NULL,
    CONSTRAINT ck_user_blocks_distinct_users CHECK ((blocker_id <> blocked_id))
);

ALTER TABLE ONLY chat_event_floors
    ADD CONSTRAINT pk_chat_event_floors PRIMARY KEY (chat_id);

ALTER TABLE ONLY chat_events
    ADD CONSTRAINT pk_chat_events PRIMARY KEY (chat_id, seq);

ALTER TABLE ONLY chat_profiles
    ADD CONSTRAINT pk_chat_profiles PRIMARY KEY (account_id);

ALTER TABLE ONLY chats
    ADD CONSTRAINT pk_chats PRIMARY KEY (id);

ALTER TABLE ONLY direct_chats
    ADD CONSTRAINT pk_direct_chats PRIMARY KEY (chat_id);

ALTER TABLE ONLY group_invites
    ADD CONSTRAINT pk_group_invites PRIMARY KEY (id);

ALTER TABLE ONLY media_assets
    ADD CONSTRAINT pk_media_assets PRIMARY KEY (id);

ALTER TABLE ONLY membership_history
    ADD CONSTRAINT pk_membership_history PRIMARY KEY (id);

ALTER TABLE ONLY memberships
    ADD CONSTRAINT pk_memberships PRIMARY KEY (id);

ALTER TABLE ONLY message_reactions
    ADD CONSTRAINT pk_message_reactions PRIMARY KEY (message_id, account_id, emoji_id);

ALTER TABLE ONLY messages
    ADD CONSTRAINT pk_messages PRIMARY KEY (id);

ALTER TABLE ONLY read_receipts
    ADD CONSTRAINT pk_read_receipts PRIMARY KEY (chat_id, sender_id);

ALTER TABLE ONLY service_inbox
    ADD CONSTRAINT pk_service_inbox PRIMARY KEY (consumer, event_id);

ALTER TABLE ONLY service_outbox
    ADD CONSTRAINT pk_service_outbox PRIMARY KEY (id);

ALTER TABLE ONLY user_blocks
    ADD CONSTRAINT pk_user_blocks PRIMARY KEY (blocker_id, blocked_id);

ALTER TABLE ONLY direct_chats
    ADD CONSTRAINT uq_direct_chats_first_account_id_second_account_id UNIQUE (first_account_id, second_account_id);

ALTER TABLE ONLY media_assets
    ADD CONSTRAINT uq_media_assets_message_id UNIQUE (message_id);

ALTER TABLE ONLY media_assets
    ADD CONSTRAINT uq_media_assets_upload_id UNIQUE (upload_id);

ALTER TABLE ONLY memberships
    ADD CONSTRAINT uq_memberships_account_id_chat_id UNIQUE (account_id, chat_id);

ALTER TABLE ONLY messages
    ADD CONSTRAINT uq_messages_asset_id UNIQUE (asset_id);

ALTER TABLE ONLY messages
    ADD CONSTRAINT uq_messages_chat_id_created_seq UNIQUE (chat_id, created_seq);

ALTER TABLE ONLY messages
    ADD CONSTRAINT uq_messages_sender_id_client_message_id UNIQUE (sender_id, client_message_id);

ALTER TABLE ONLY service_outbox
    ADD CONSTRAINT uq_service_outbox_event_id UNIQUE (event_id);

CREATE INDEX ix_chat_events_created_at_chat_id_seq ON chat_events USING btree (created_at, chat_id, seq);

CREATE INDEX ix_chats_closed_at ON chats USING btree (closed_at);

CREATE INDEX ix_group_invites_inviter_id_recipient_id ON group_invites USING btree (inviter_id, recipient_id);

CREATE INDEX ix_group_invites_recipient_id_expires_at ON group_invites USING btree (recipient_id, expires_at);

CREATE INDEX ix_media_assets_chat_id ON media_assets USING btree (chat_id);

CREATE INDEX ix_media_assets_owner_id_created_at ON media_assets USING btree (owner_id, created_at);

CREATE INDEX ix_media_assets_status_available_at ON media_assets USING btree (status, available_at);

CREATE INDEX ix_membership_history_chat_id ON membership_history USING btree (chat_id);

CREATE INDEX ix_memberships_chat_id ON memberships USING btree (chat_id);

CREATE INDEX ix_messages_chat_sender_seq ON messages USING btree (chat_id, sender_id, created_seq);

CREATE INDEX ix_service_outbox_owner ON service_outbox USING btree (owner);

CREATE UNIQUE INDEX uq_group_avatar ON media_assets USING btree (chat_id) WHERE (((kind)::text = 'avatar'::text) AND ((status)::text = 'attached'::text) AND (chat_id IS NOT NULL));

CREATE UNIQUE INDEX uq_group_owner ON memberships USING btree (chat_id) WHERE ((role)::text = 'owner'::text);

CREATE UNIQUE INDEX uq_pending_group_invite ON group_invites USING btree (chat_id, recipient_id) WHERE (resolved_at IS NULL);

CREATE UNIQUE INDEX uq_profile_avatar ON media_assets USING btree (owner_id) WHERE (((kind)::text = 'avatar'::text) AND ((status)::text = 'attached'::text) AND (chat_id IS NULL));

CREATE TRIGGER media_job_on_status BEFORE UPDATE OF status ON media_assets FOR EACH ROW WHEN ((current_setting('simplechat.service'::text, true) = 'chat'::text)) EXECUTE FUNCTION schedule_media_job();

CREATE TRIGGER schedule_new_message AFTER INSERT ON messages FOR EACH ROW WHEN (((new.deleted_at IS NULL) AND (current_setting('simplechat.service'::text, true) = 'chat'::text))) EXECUTE FUNCTION schedule_message_push();

ALTER TABLE ONLY chat_event_floors
    ADD CONSTRAINT fk_chat_event_floors_chat_id_chats FOREIGN KEY (chat_id) REFERENCES chats(id) ON DELETE CASCADE;

ALTER TABLE ONLY chat_events
    ADD CONSTRAINT fk_chat_events_chat_id_chats FOREIGN KEY (chat_id) REFERENCES chats(id);

ALTER TABLE ONLY direct_chats
    ADD CONSTRAINT fk_direct_chats_chat_id_chats FOREIGN KEY (chat_id) REFERENCES chats(id) DEFERRABLE INITIALLY DEFERRED;

ALTER TABLE ONLY group_invites
    ADD CONSTRAINT fk_group_invites_chat_id_chats FOREIGN KEY (chat_id) REFERENCES chats(id) ON DELETE CASCADE;

ALTER TABLE ONLY membership_history
    ADD CONSTRAINT fk_membership_history_chat_id_chats FOREIGN KEY (chat_id) REFERENCES chats(id) ON DELETE CASCADE;

ALTER TABLE ONLY memberships
    ADD CONSTRAINT fk_memberships_chat_id_chats FOREIGN KEY (chat_id) REFERENCES chats(id);

ALTER TABLE ONLY message_reactions
    ADD CONSTRAINT fk_message_reactions_message_id_messages FOREIGN KEY (message_id) REFERENCES messages(id) ON DELETE CASCADE;

ALTER TABLE ONLY messages
    ADD CONSTRAINT fk_messages_asset_id_media_assets FOREIGN KEY (asset_id) REFERENCES media_assets(id);

ALTER TABLE ONLY messages
    ADD CONSTRAINT fk_messages_chat_id_chats FOREIGN KEY (chat_id) REFERENCES chats(id);

ALTER TABLE ONLY read_receipts
    ADD CONSTRAINT fk_read_receipts_chat_id_chats FOREIGN KEY (chat_id) REFERENCES chats(id) ON DELETE CASCADE;

CREATE POLICY per_service ON service_inbox USING (((owner)::text = CURRENT_USER)) WITH CHECK (((owner)::text = CURRENT_USER));

CREATE POLICY per_service ON service_outbox USING (((owner)::text = CURRENT_USER)) WITH CHECK (((owner)::text = CURRENT_USER));

ALTER TABLE service_inbox ENABLE ROW LEVEL SECURITY;

ALTER TABLE service_outbox ENABLE ROW LEVEL SECURITY;

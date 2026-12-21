-- Identity schema at the 0018 cutover. Local constraints and triggers only.

CREATE FUNCTION sc_identity_event() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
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
        END $$;

CREATE FUNCTION schedule_security_push() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
        BEGIN
            INSERT INTO service_outbox(topic, key, kind, payload)
            VALUES ('notification.commands.v1', NEW.account_id, 'push.security',
                    jsonb_build_object('security_event_id', NEW.id));
            RETURN NULL;
        END; $$;

CREATE TABLE accounts (
    id uuid NOT NULL,
    login varchar(32) NOT NULL,
    password_hash varchar,
    is_admin boolean DEFAULT false NOT NULL,
    created_at timestamptz NOT NULL,
    security_version integer DEFAULT 1 NOT NULL,
    totp_secret bytea,
    totp_step integer,
    approval_required boolean DEFAULT false NOT NULL,
    CONSTRAINT ck_accounts_login_format CHECK (((login)::text ~ '^[a-z0-9_]{4,32}$'::text))
);

CREATE TABLE approval_requests (
    request_id uuid NOT NULL,
    account_id uuid NOT NULL,
    version integer NOT NULL,
    session_id uuid,
    phrase varchar NOT NULL,
    created_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    device_name varchar NOT NULL,
    os varchar,
    app_version varchar,
    ip varchar,
    client varchar(3) NOT NULL,
    digest bytea NOT NULL,
    granted boolean DEFAULT false NOT NULL
);

CREATE TABLE auth_challenges (
    id uuid NOT NULL,
    action varchar(64) NOT NULL,
    target uuid,
    account_id uuid,
    session_id uuid,
    version integer,
    expires_at timestamptz NOT NULL,
    data bytea NOT NULL
);

CREATE TABLE auth_keys (
    id uuid NOT NULL,
    name varchar(80) NOT NULL,
    trusted boolean NOT NULL,
    created_at timestamptz NOT NULL,
    last_used_at timestamptz,
    account_id uuid NOT NULL,
    credential_id bytea NOT NULL,
    public_key bytea NOT NULL,
    counter bigint NOT NULL
);

CREATE TABLE invite_redemptions (
    account_id uuid NOT NULL,
    invite_id uuid NOT NULL,
    redeemed_at timestamptz NOT NULL
);

CREATE TABLE invites (
    id uuid NOT NULL,
    issuer_id uuid NOT NULL,
    code_hash bytea NOT NULL,
    max_uses integer NOT NULL,
    uses integer DEFAULT 0 NOT NULL,
    created_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    CONSTRAINT ck_invites_code_hash_length CHECK ((octet_length(code_hash) = 32)),
    CONSTRAINT ck_invites_expiration CHECK ((expires_at > created_at)),
    CONSTRAINT ck_invites_uses_range CHECK (((max_uses > 0) AND ((uses >= 0) AND (uses <= max_uses))))
);

CREATE TABLE profiles (
    account_id uuid NOT NULL,
    username varchar(32) NOT NULL,
    display_name varchar(80) NOT NULL,
    CONSTRAINT ck_profiles_name_length CHECK (((char_length((display_name)::text) >= 1) AND (char_length((display_name)::text) <= 80))),
    CONSTRAINT ck_profiles_username_format CHECK (((username)::text ~ '^[a-z0-9_]{4,32}$'::text))
);

CREATE TABLE protection_operations (
    account_id uuid NOT NULL,
    operation_id uuid NOT NULL,
    created_at timestamptz NOT NULL,
    completed boolean DEFAULT false NOT NULL,
    checks integer DEFAULT 0 NOT NULL
);

CREATE TABLE recovery_codes (
    batch_id uuid NOT NULL,
    account_id uuid NOT NULL,
    hashes bytea[] NOT NULL,
    issued_at timestamptz NOT NULL,
    session_id uuid,
    version integer
);

CREATE TABLE recovery_contacts (
    owner uuid NOT NULL,
    contact uuid NOT NULL,
    accepted boolean NOT NULL
);

CREATE TABLE recovery_requests (
    request_id uuid NOT NULL,
    account_id uuid NOT NULL,
    version integer NOT NULL,
    purpose varchar(12) NOT NULL,
    method varchar(12) NOT NULL,
    phrase varchar NOT NULL,
    public_key bytea NOT NULL,
    created_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    contacts uuid[] NOT NULL,
    voters uuid[] NOT NULL,
    ready_at timestamptz,
    session_hash bytea,
    session_until timestamptz,
    totp bytea,
    hashes bytea[] NOT NULL
);

CREATE TABLE refresh_operations (
    session_id uuid NOT NULL,
    request_id uuid NOT NULL,
    valid_until timestamptz NOT NULL,
    ciphertext bytea NOT NULL
);

CREATE TABLE refresh_tokens (
    digest bytea NOT NULL,
    session_id uuid NOT NULL,
    generation integer NOT NULL,
    issued_at timestamptz NOT NULL,
    consumed_at timestamptz
);

CREATE TABLE security_events (
    id bigint NOT NULL,
    account_id uuid NOT NULL,
    kind varchar(32) NOT NULL,
    created_at timestamptz NOT NULL,
    session_id uuid,
    device_name varchar NOT NULL,
    os varchar,
    version varchar,
    ip varchar,
    region varchar,
    count integer NOT NULL,
    important boolean NOT NULL,
    superseded boolean DEFAULT false NOT NULL,
    CONSTRAINT ck_security_events_positive_count CHECK ((count > 0))
);

ALTER TABLE security_events ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY (
    SEQUENCE NAME security_events_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    MAXVALUE 9007199254740991
    CACHE 1
);

CREATE TABLE security_preferences (
    account_id uuid NOT NULL,
    last_read_id bigint DEFAULT '0'::bigint NOT NULL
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

CREATE TABLE sessions (
    id uuid NOT NULL,
    account_id uuid NOT NULL,
    client varchar(3) NOT NULL,
    created_at timestamptz NOT NULL,
    last_user_activity_at timestamptz NOT NULL,
    generation integer NOT NULL,
    access_hash bytea NOT NULL,
    access_expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    device_name varchar(80) NOT NULL,
    os varchar(64),
    version varchar(32),
    ip varchar(45),
    region varchar(80),
    restricted_until timestamptz,
    CONSTRAINT ck_sessions_client CHECK (((client)::text = ANY ((ARRAY['ios'::varchar, 'web'::varchar])::text[])))
);

CREATE TABLE ws_tickets (
    digest bytea NOT NULL,
    session_id uuid NOT NULL,
    generation integer NOT NULL,
    expires_at timestamptz NOT NULL
);

ALTER TABLE ONLY accounts
    ADD CONSTRAINT pk_accounts PRIMARY KEY (id);

ALTER TABLE ONLY approval_requests
    ADD CONSTRAINT pk_approval_requests PRIMARY KEY (request_id);

ALTER TABLE ONLY auth_challenges
    ADD CONSTRAINT pk_auth_challenges PRIMARY KEY (id);

ALTER TABLE ONLY auth_keys
    ADD CONSTRAINT pk_auth_keys PRIMARY KEY (id);

ALTER TABLE ONLY invite_redemptions
    ADD CONSTRAINT pk_invite_redemptions PRIMARY KEY (account_id);

ALTER TABLE ONLY invites
    ADD CONSTRAINT pk_invites PRIMARY KEY (id);

ALTER TABLE ONLY profiles
    ADD CONSTRAINT pk_profiles PRIMARY KEY (account_id);

ALTER TABLE ONLY protection_operations
    ADD CONSTRAINT pk_protection_operations PRIMARY KEY (account_id, operation_id);

ALTER TABLE ONLY recovery_codes
    ADD CONSTRAINT pk_recovery_codes PRIMARY KEY (batch_id);

ALTER TABLE ONLY recovery_contacts
    ADD CONSTRAINT pk_recovery_contacts PRIMARY KEY (owner, contact);

ALTER TABLE ONLY recovery_requests
    ADD CONSTRAINT pk_recovery_requests PRIMARY KEY (request_id);

ALTER TABLE ONLY refresh_operations
    ADD CONSTRAINT pk_refresh_operations PRIMARY KEY (session_id);

ALTER TABLE ONLY refresh_tokens
    ADD CONSTRAINT pk_refresh_tokens PRIMARY KEY (digest);

ALTER TABLE ONLY security_events
    ADD CONSTRAINT pk_security_events PRIMARY KEY (id);

ALTER TABLE ONLY security_preferences
    ADD CONSTRAINT pk_security_preferences PRIMARY KEY (account_id);

ALTER TABLE ONLY service_outbox
    ADD CONSTRAINT pk_service_outbox PRIMARY KEY (id);

ALTER TABLE ONLY sessions
    ADD CONSTRAINT pk_sessions PRIMARY KEY (id);

ALTER TABLE ONLY ws_tickets
    ADD CONSTRAINT pk_ws_tickets PRIMARY KEY (digest);

ALTER TABLE ONLY accounts
    ADD CONSTRAINT uq_accounts_login UNIQUE (login);

ALTER TABLE ONLY approval_requests
    ADD CONSTRAINT uq_approval_requests_session_id UNIQUE (session_id);

ALTER TABLE ONLY auth_keys
    ADD CONSTRAINT uq_auth_keys_credential_id UNIQUE (credential_id);

ALTER TABLE ONLY invites
    ADD CONSTRAINT uq_invites_code_hash UNIQUE (code_hash);

ALTER TABLE ONLY profiles
    ADD CONSTRAINT uq_profiles_username UNIQUE (username);

ALTER TABLE ONLY refresh_tokens
    ADD CONSTRAINT uq_refresh_tokens_session_id_generation UNIQUE (session_id, generation);

ALTER TABLE ONLY service_outbox
    ADD CONSTRAINT uq_service_outbox_event_id UNIQUE (event_id);

ALTER TABLE ONLY sessions
    ADD CONSTRAINT uq_sessions_access_hash UNIQUE (access_hash);

CREATE INDEX ix_approval_requests_account_id ON approval_requests USING btree (account_id);

CREATE INDEX ix_approval_requests_expires_at ON approval_requests USING btree (expires_at);

CREATE INDEX ix_auth_challenges_expires_at ON auth_challenges USING btree (expires_at);

CREATE INDEX ix_auth_keys_account_id ON auth_keys USING btree (account_id);

CREATE INDEX ix_invite_redemptions_invite_id ON invite_redemptions USING btree (invite_id);

CREATE INDEX ix_invites_issuer_id ON invites USING btree (issuer_id);

CREATE INDEX ix_protection_operations_created_at ON protection_operations USING btree (created_at);

CREATE INDEX ix_recovery_codes_account_id ON recovery_codes USING btree (account_id);

CREATE INDEX ix_recovery_contacts_contact ON recovery_contacts USING btree (contact);

CREATE INDEX ix_recovery_requests_account_id ON recovery_requests USING btree (account_id);

CREATE INDEX ix_recovery_requests_expires_at ON recovery_requests USING btree (expires_at);

CREATE INDEX ix_refresh_operations_valid_until ON refresh_operations USING btree (valid_until);

CREATE INDEX ix_security_events_account_id_id ON security_events USING btree (account_id, id);

CREATE INDEX ix_security_events_account_id_kind_ip_created_at ON security_events USING btree (account_id, kind, ip, created_at);

CREATE INDEX ix_security_events_created_at_id ON security_events USING btree (created_at, id);

CREATE INDEX ix_service_outbox_owner ON service_outbox USING btree (owner);

CREATE INDEX ix_sessions_account_id ON sessions USING btree (account_id);

CREATE INDEX ix_sessions_network_activity ON sessions USING btree (last_user_activity_at) WHERE (ip IS NOT NULL);

CREATE INDEX ix_ws_tickets_expires_at ON ws_tickets USING btree (expires_at);

CREATE INDEX ix_ws_tickets_session_id ON ws_tickets USING btree (session_id);

CREATE UNIQUE INDEX uq_confirmed_codes ON recovery_codes USING btree (account_id) WHERE (session_id IS NULL);

CREATE TRIGGER sc_profile_event AFTER INSERT OR UPDATE ON profiles FOR EACH ROW EXECUTE FUNCTION sc_identity_event();

CREATE TRIGGER sc_session_event AFTER UPDATE OF revoked_at ON sessions FOR EACH ROW EXECUTE FUNCTION sc_identity_event();

CREATE TRIGGER schedule_security_event AFTER INSERT ON security_events FOR EACH ROW WHEN ((new.important AND (NOT new.superseded) AND (current_setting('simplechat.service'::text, true) = 'identity'::text))) EXECUTE FUNCTION schedule_security_push();

ALTER TABLE ONLY approval_requests
    ADD CONSTRAINT fk_approval_requests_account_id_accounts FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE;

ALTER TABLE ONLY approval_requests
    ADD CONSTRAINT fk_approval_requests_session_id_sessions FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE;

ALTER TABLE ONLY auth_challenges
    ADD CONSTRAINT fk_auth_challenges_account_id_accounts FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE;

ALTER TABLE ONLY auth_keys
    ADD CONSTRAINT fk_auth_keys_account_id_accounts FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE;

ALTER TABLE ONLY invite_redemptions
    ADD CONSTRAINT fk_invite_redemptions_account_id_accounts FOREIGN KEY (account_id) REFERENCES accounts(id);

ALTER TABLE ONLY invite_redemptions
    ADD CONSTRAINT fk_invite_redemptions_invite_id_invites FOREIGN KEY (invite_id) REFERENCES invites(id);

ALTER TABLE ONLY invites
    ADD CONSTRAINT fk_invites_issuer_id_accounts FOREIGN KEY (issuer_id) REFERENCES accounts(id);

ALTER TABLE ONLY profiles
    ADD CONSTRAINT fk_profiles_account_id_accounts FOREIGN KEY (account_id) REFERENCES accounts(id);

ALTER TABLE ONLY protection_operations
    ADD CONSTRAINT fk_protection_operations_account_id_accounts FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE;

ALTER TABLE ONLY recovery_codes
    ADD CONSTRAINT fk_recovery_codes_account_id_accounts FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE;

ALTER TABLE ONLY recovery_contacts
    ADD CONSTRAINT fk_recovery_contacts_contact_accounts FOREIGN KEY (contact) REFERENCES accounts(id) ON DELETE CASCADE;

ALTER TABLE ONLY recovery_contacts
    ADD CONSTRAINT fk_recovery_contacts_owner_accounts FOREIGN KEY (owner) REFERENCES accounts(id) ON DELETE CASCADE;

ALTER TABLE ONLY recovery_requests
    ADD CONSTRAINT fk_recovery_requests_account_id_accounts FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE;

ALTER TABLE ONLY refresh_operations
    ADD CONSTRAINT fk_refresh_operations_session_id_sessions FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE;

ALTER TABLE ONLY refresh_tokens
    ADD CONSTRAINT fk_refresh_tokens_session_id_sessions FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE;

ALTER TABLE ONLY security_events
    ADD CONSTRAINT fk_security_events_account_id_accounts FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE;

ALTER TABLE ONLY security_preferences
    ADD CONSTRAINT fk_security_preferences_account_id_accounts FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE;

ALTER TABLE ONLY sessions
    ADD CONSTRAINT fk_sessions_account_id_accounts FOREIGN KEY (account_id) REFERENCES accounts(id);

ALTER TABLE ONLY ws_tickets
    ADD CONSTRAINT fk_ws_tickets_session_id_sessions FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE;

CREATE POLICY per_service ON service_outbox USING (((owner)::text = CURRENT_USER)) WITH CHECK (((owner)::text = CURRENT_USER));

ALTER TABLE service_outbox ENABLE ROW LEVEL SECURITY;

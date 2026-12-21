-- Notifications schema at the 0018 cutover. Local constraints and triggers only.

CREATE TABLE push_devices (
    id uuid NOT NULL,
    account_id uuid NOT NULL,
    session_id uuid NOT NULL,
    digest bytea NOT NULL,
    ciphertext bytea NOT NULL,
    registered_at timestamptz DEFAULT clock_timestamp() NOT NULL,
    bound_at timestamptz DEFAULT clock_timestamp() NOT NULL
);

CREATE TABLE push_jobs (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    device_id uuid NOT NULL,
    message_id uuid,
    membership_id uuid,
    event_id bigint,
    created_at timestamptz DEFAULT now() NOT NULL,
    available_at timestamptz DEFAULT now() NOT NULL,
    lease uuid,
    attempts integer DEFAULT 0 NOT NULL,
    failed_at timestamptz,
    last_error varchar,
    traceparent varchar(55) DEFAULT NULLIF(current_setting('simplechat.traceparent'::text, true), ''::text),
    CONSTRAINT ck_push_jobs_target CHECK ((((message_id IS NOT NULL) AND (membership_id IS NOT NULL) AND (event_id IS NULL)) OR ((message_id IS NULL) AND (membership_id IS NULL) AND (event_id IS NOT NULL))))
);

CREATE TABLE service_inbox (
    consumer varchar NOT NULL,
    event_id uuid NOT NULL,
    owner varchar DEFAULT CURRENT_USER NOT NULL,
    received_at timestamptz DEFAULT now() NOT NULL
);

ALTER TABLE ONLY push_devices
    ADD CONSTRAINT pk_push_devices PRIMARY KEY (id);

ALTER TABLE ONLY push_jobs
    ADD CONSTRAINT pk_push_jobs PRIMARY KEY (id);

ALTER TABLE ONLY service_inbox
    ADD CONSTRAINT pk_service_inbox PRIMARY KEY (consumer, event_id);

ALTER TABLE ONLY push_devices
    ADD CONSTRAINT uq_push_devices_digest UNIQUE (digest);

ALTER TABLE ONLY push_devices
    ADD CONSTRAINT uq_push_devices_session_id UNIQUE (session_id);

ALTER TABLE ONLY push_jobs
    ADD CONSTRAINT uq_push_jobs_device_id_event_id UNIQUE (device_id, event_id);

ALTER TABLE ONLY push_jobs
    ADD CONSTRAINT uq_push_jobs_device_id_message_id UNIQUE (device_id, message_id);

CREATE INDEX ix_push_devices_account_id ON push_devices USING btree (account_id);

CREATE INDEX ix_push_jobs_created_at ON push_jobs USING btree (created_at);

CREATE INDEX ix_push_jobs_ready ON push_jobs USING btree (available_at) WHERE (failed_at IS NULL);

ALTER TABLE ONLY push_jobs
    ADD CONSTRAINT fk_push_jobs_device_id_push_devices FOREIGN KEY (device_id) REFERENCES push_devices(id) ON DELETE CASCADE;

CREATE POLICY per_service ON service_inbox USING (((owner)::text = CURRENT_USER)) WITH CHECK (((owner)::text = CURRENT_USER));

ALTER TABLE service_inbox ENABLE ROW LEVEL SECURITY;

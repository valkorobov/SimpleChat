-- Old workers and iOS clients can still insert a registration without a channel.
ALTER TABLE push_devices
    ADD COLUMN channel varchar NOT NULL DEFAULT 'apns',
    ADD COLUMN web_mode varchar,
    ADD COLUMN web_key_id varchar,
    ADD CONSTRAINT ck_push_devices_channel CHECK (
        (channel = 'apns' AND web_mode IS NULL AND web_key_id IS NULL)
        OR (channel = 'web' AND preview_version IS NULL AND preview_public_key IS NULL
            AND web_mode IS NOT NULL AND web_mode IN ('hidden', 'full')
            AND web_key_id IS NOT NULL AND web_key_id ~ '^[A-Za-z0-9_-]{1,64}$')
    );

-- Keep the last revision after unsubscribe, including when a first PUT is in flight.
CREATE TABLE web_push_state (
    session_id uuid CONSTRAINT pk_web_push_state PRIMARY KEY,
    revision varchar NOT NULL
);

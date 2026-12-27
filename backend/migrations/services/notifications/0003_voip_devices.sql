-- Call authorization is independent of the ordinary alert token. Foreground-only
-- clients can register a credential even when PushKit has not yet supplied a token.
CREATE TABLE voip_devices (
    id uuid CONSTRAINT pk_voip_devices PRIMARY KEY,
    account_id uuid NOT NULL,
    session_id uuid NOT NULL CONSTRAINT uq_voip_devices_session_id UNIQUE,
    secret_digest bytea NOT NULL,
    digest bytea CONSTRAINT uq_voip_devices_digest UNIQUE,
    ciphertext bytea,
    registered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    last_ring bytea,
    CONSTRAINT ck_voip_devices_token CHECK ((digest IS NULL) = (ciphertext IS NULL))
);

CREATE INDEX ix_voip_devices_account_id ON voip_devices (account_id);

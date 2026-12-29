-- One short-lived ActivityKit token per waiting room seat. No message jobs.
CREATE TABLE call_activities (
    id uuid CONSTRAINT pk_call_activities PRIMARY KEY,
    account_id uuid NOT NULL,
    session_id uuid NOT NULL,
    room_id uuid NOT NULL,
    endpoint_id uuid NOT NULL,
    seat_id uuid NOT NULL CONSTRAINT uq_call_activities_seat_id UNIQUE,
    version bigint NOT NULL,
    digest bytea NOT NULL CONSTRAINT uq_call_activities_digest UNIQUE,
    ciphertext bytea NOT NULL,
    approved_version bigint,
    expires_at timestamptz NOT NULL
);
CREATE INDEX ix_call_activities_session_id ON call_activities (session_id);
CREATE INDEX ix_call_activities_expires_at ON call_activities (expires_at);

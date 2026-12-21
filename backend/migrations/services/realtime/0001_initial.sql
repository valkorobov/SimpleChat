-- Realtime schema at the 0018 cutover. Local constraints and triggers only.

CREATE TABLE account_presence (
    account_id uuid NOT NULL,
    last_seen_at timestamptz NOT NULL
);

ALTER TABLE ONLY account_presence
    ADD CONSTRAINT pk_account_presence PRIMARY KEY (account_id);

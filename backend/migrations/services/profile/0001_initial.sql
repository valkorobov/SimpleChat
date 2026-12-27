CREATE TABLE public_profiles (
    account_id uuid NOT NULL,
    username varchar(32) NOT NULL,
    display_name varchar(80) NOT NULL,
    profile_version bigint NOT NULL,
    CONSTRAINT pk_public_profiles PRIMARY KEY (account_id),
    CONSTRAINT uq_public_profiles_username UNIQUE (username),
    CONSTRAINT ck_public_profiles_username_format CHECK (username ~ '^[a-z0-9_]{4,32}$'),
    CONSTRAINT ck_public_profiles_name_length CHECK (char_length(display_name) BETWEEN 1 AND 80),
    CONSTRAINT ck_public_profiles_positive_version CHECK (profile_version > 0)
);

CREATE TABLE service_inbox (
    consumer varchar NOT NULL,
    event_id uuid NOT NULL,
    owner varchar DEFAULT CURRENT_USER NOT NULL,
    received_at timestamptz DEFAULT now() NOT NULL,
    CONSTRAINT pk_service_inbox PRIMARY KEY (consumer, event_id)
);

CREATE POLICY per_service ON service_inbox
    USING (owner = CURRENT_USER) WITH CHECK (owner = CURRENT_USER);
ALTER TABLE service_inbox ENABLE ROW LEVEL SECURITY;

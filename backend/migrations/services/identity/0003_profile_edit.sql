-- Keep profiles.username for existing readers, auth responses and the v2 outbox.
-- No profile UPDATE during backfill: an upgrade is not an edit.
ALTER TABLE profiles
    ADD COLUMN bio varchar(160),
    ADD COLUMN username_changed_at timestamptz;

CREATE TABLE username_claims (
    username varchar(32) PRIMARY KEY CHECK (username ~ '^[a-z0-9_]{4,32}$'),
    account_id uuid NOT NULL REFERENCES accounts(id),
    available_at timestamptz
);
CREATE UNIQUE INDEX uq_username_claims_active ON username_claims(account_id)
    WHERE available_at IS NULL;
CREATE INDEX ix_username_claims_expiry ON username_claims(available_at)
    WHERE available_at IS NOT NULL;

CREATE TABLE username_history (
    account_id uuid NOT NULL REFERENCES accounts(id),
    username varchar(32) NOT NULL CHECK (username ~ '^[a-z0-9_]{4,32}$'),
    started_at timestamptz NOT NULL,
    ended_at timestamptz CHECK (ended_at >= started_at),
    PRIMARY KEY (account_id, started_at, username)
);
CREATE UNIQUE INDEX uq_username_history_active ON username_history(account_id)
    WHERE ended_at IS NULL;
CREATE UNIQUE INDEX uq_username_history_name ON username_history(username)
    WHERE ended_at IS NULL;
CREATE INDEX ix_username_history_expiry ON username_history(ended_at)
    WHERE ended_at IS NOT NULL;

CREATE FUNCTION sc_verify_usernames() RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (
        SELECT FROM profiles p
        FULL JOIN (SELECT * FROM username_claims WHERE available_at IS NULL) c
            USING (account_id, username)
        FULL JOIN (SELECT * FROM username_history WHERE ended_at IS NULL) h
            USING (account_id, username)
        WHERE p.account_id IS NULL OR c.account_id IS NULL OR h.account_id IS NULL
    ) THEN
        RAISE EXCEPTION 'Profile username registry mismatch';
    END IF;
END $$;

-- Only registrations from before the registry existed can be reconstructed.
-- Never infer a missing reservation or a later ownership period from a profile.
CREATE FUNCTION sc_seed_usernames() RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO username_claims(username, account_id)
        SELECT username, account_id FROM profiles WHERE username_changed_at IS NULL
        ON CONFLICT DO NOTHING;
    INSERT INTO username_history(account_id, username, started_at)
        SELECT p.account_id, p.username, a.created_at
        FROM profiles p JOIN accounts a ON a.id=p.account_id
        WHERE p.username_changed_at IS NULL
        ON CONFLICT DO NOTHING;
    PERFORM sc_verify_usernames();
END $$;

SELECT sc_seed_usernames();

-- Cover absent keys as well. All writers take locks in the same order and the
-- application samples its clock after waiting for both names.
CREATE FUNCTION sc_lock_usernames(first_name text, second_name text) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    name text;
BEGIN
    FOR name IN SELECT value FROM unnest(ARRAY[first_name,second_name]) value
                 WHERE value IS NOT NULL ORDER BY value COLLATE "C"
    LOOP
        PERFORM pg_advisory_xact_lock(hashtextextended('username:' || name, 0));
    END LOOP;
END $$;

-- Old instances use INSERT ... ON CONFLICT DO NOTHING RETURNING account_id.
-- A reserved name must look exactly like a taken name to those instances too.
CREATE FUNCTION sc_guard_username() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    effective_at timestamptz;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF OLD.username = NEW.username THEN
            RETURN NEW;
        END IF;
        PERFORM sc_lock_usernames(OLD.username, NEW.username);
        effective_at := NEW.username_changed_at;
        IF effective_at IS NULL OR effective_at < OLD.username_changed_at + interval '168 hours' THEN
            RAISE EXCEPTION 'Invalid username change time';
        END IF;
    ELSE
        PERFORM sc_lock_usernames(NEW.username, NULL);
        SELECT created_at INTO STRICT effective_at FROM accounts WHERE id=NEW.account_id;
    END IF;
    IF EXISTS (
        SELECT FROM username_claims WHERE username=NEW.username
        AND (available_at IS NULL OR (account_id <> NEW.account_id AND available_at > effective_at))
    ) THEN
        RETURN NULL;
    END IF;
    RETURN NEW;
END $$;

-- AFTER runs only for writes that actually won. The existing profile_version
-- trigger and outbox participate in this transaction, including rollbacks.
CREATE FUNCTION sc_record_username() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    effective_at timestamptz;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF OLD.username = NEW.username THEN
            RETURN NULL;
        END IF;
        effective_at := NEW.username_changed_at;
        UPDATE username_claims SET available_at=effective_at + interval '2160 hours'
            WHERE username=OLD.username AND account_id=OLD.account_id AND available_at IS NULL;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Active username claim missing';
        END IF;
        UPDATE username_history SET ended_at=effective_at
            WHERE username=OLD.username AND account_id=OLD.account_id AND ended_at IS NULL;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Active username history missing';
        END IF;
    ELSE
        SELECT created_at INTO STRICT effective_at FROM accounts WHERE id=NEW.account_id;
    END IF;
    INSERT INTO username_claims(username, account_id)
        VALUES (NEW.username, NEW.account_id)
        ON CONFLICT (username) DO UPDATE SET account_id=EXCLUDED.account_id, available_at=NULL
        WHERE username_claims.available_at IS NOT NULL
        AND (username_claims.account_id=EXCLUDED.account_id OR username_claims.available_at <= effective_at);
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Username claim changed while locked';
    END IF;
    INSERT INTO username_history(account_id, username, started_at)
        VALUES (NEW.account_id, NEW.username, effective_at);
    RETURN NULL;
END $$;

CREATE TRIGGER sc_guard_username BEFORE INSERT OR UPDATE OF username ON profiles
    FOR EACH ROW EXECUTE FUNCTION sc_guard_username();
CREATE TRIGGER sc_record_username AFTER INSERT OR UPDATE OF username ON profiles
    FOR EACH ROW EXECUTE FUNCTION sc_record_username();

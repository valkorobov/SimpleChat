-- Version 1 covers both pre-existing rows and newly registered accounts.
ALTER TABLE profiles
    ADD COLUMN profile_version bigint NOT NULL DEFAULT 1,
    ADD CONSTRAINT ck_profiles_positive_version CHECK (profile_version > 0);

CREATE FUNCTION sc_bump_profile_version() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
    BEGIN
        NEW.profile_version := OLD.profile_version + 1;
        RETURN NEW;
    END $$;

CREATE TRIGGER sc_profile_version BEFORE UPDATE ON profiles
    FOR EACH ROW EXECUTE FUNCTION sc_bump_profile_version();

-- Leave session revocation on the previous trigger function. Chat can keep
-- consuming the original two fields while Profile also reads the version.
CREATE FUNCTION sc_publish_profile() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
    BEGIN
        IF current_setting('simplechat.service', true) = 'identity' THEN
            INSERT INTO service_outbox(topic, key, kind, payload)
            VALUES ('identity.events.v1', NEW.account_id, 'profile.changed',
                    jsonb_build_object('username', NEW.username,
                                       'display_name', NEW.display_name,
                                       'profile_version', NEW.profile_version));
        END IF;
        RETURN NULL;
    END $$;

CREATE OR REPLACE TRIGGER sc_profile_event AFTER INSERT OR UPDATE ON profiles
    FOR EACH ROW EXECUTE FUNCTION sc_publish_profile();

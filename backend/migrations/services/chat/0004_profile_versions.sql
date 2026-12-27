-- Zero is an unknown legacy version. Refresh it from Identity on first
-- contact or during the startup scan, even if a timestamp looks current.
ALTER TABLE chat_profiles
    ADD COLUMN profile_version bigint NOT NULL DEFAULT 0,
    ADD CONSTRAINT ck_chat_profiles_version CHECK (profile_version >= 0);

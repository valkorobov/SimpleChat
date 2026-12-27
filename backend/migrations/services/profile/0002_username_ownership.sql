-- Deploy authoritative lookups before this migration. Changes for different
-- accounts can arrive out of order when a previously held name is reassigned.
-- Only Identity enforces uniqueness. This table is keyed by account_id.
ALTER TABLE public_profiles DROP CONSTRAINT uq_public_profiles_username;

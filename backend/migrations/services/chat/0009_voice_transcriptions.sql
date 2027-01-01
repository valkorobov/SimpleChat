-- Only sc_chat gets table grants. Chat Read/Write cannot fetch derived text.
CREATE TABLE voice_transcriptions (
    message_id uuid PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    asset_id uuid NOT NULL,
    job_id uuid NOT NULL CONSTRAINT uq_voice_transcriptions_job_id UNIQUE,
    model text NOT NULL,
    state text NOT NULL CHECK (state IN ('queued','running','ready','failed','no_speech')),
    account_id uuid,
    membership_id uuid REFERENCES memberships(id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL,
    available_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    started_at timestamptz,
    finished_at timestamptz,
    attempts integer NOT NULL CHECK (attempts BETWEEN 0 AND 2),
    lease uuid,
    lease_until timestamptz,
    receipt bytea,
    transcript text CHECK (octet_length(transcript) BETWEEN 1 AND 65536),
    failure text CHECK (failure IN ('temporary','invalid')),
    CHECK ((state = 'ready') = (transcript IS NOT NULL)),
    CHECK ((state = 'failed') = (failure IS NOT NULL)),
    CHECK ((state = 'running') = (lease IS NOT NULL)),
    CHECK ((state = 'running') = (lease_until IS NOT NULL)),
    CHECK ((state IN ('queued','running')) = (account_id IS NOT NULL)),
    CHECK ((state IN ('queued','running')) = (membership_id IS NOT NULL)),
    CHECK ((state IN ('queued','running')) = (finished_at IS NULL))
);
CREATE UNIQUE INDEX uq_voice_running ON voice_transcriptions (state) WHERE state='running';
CREATE INDEX ix_voice_pending ON voice_transcriptions (created_at) WHERE state IN ('queued','running');
CREATE INDEX ix_voice_expires ON voice_transcriptions (expires_at);
CREATE INDEX ix_voice_requester ON voice_transcriptions (membership_id) WHERE membership_id IS NOT NULL;

-- Soft deletion clears asset_id, so a cascade on messages.id alone is insufficient.
-- Keep the effect local to this message, including when sc_chat_write makes the update.
CREATE FUNCTION erase_voice_transcription() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    DELETE FROM public.voice_transcriptions
        WHERE message_id=OLD.id AND asset_id=OLD.asset_id;
    RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION erase_voice_transcription() FROM PUBLIC;
CREATE TRIGGER voice_transcription_detached AFTER UPDATE OF asset_id ON messages
    FOR EACH ROW WHEN (OLD.kind='voice' AND NEW.asset_id IS DISTINCT FROM OLD.asset_id)
    EXECUTE FUNCTION erase_voice_transcription();

-- Token-only clients keep a NULL version. V1 with no key means previews are disabled.
ALTER TABLE push_devices
    ADD COLUMN preview_version integer,
    ADD COLUMN preview_public_key bytea,
    ADD CONSTRAINT ck_push_devices_preview CHECK (
        (preview_version IS NULL AND preview_public_key IS NULL)
        OR (preview_version IS NOT NULL AND preview_version = 1 AND
            (preview_public_key IS NULL OR octet_length(preview_public_key) = 65))
    );

-- A message and a group change each target an original membership. A security event
-- belongs to the account and cannot carry a membership.
ALTER TABLE push_jobs
    ADD COLUMN membership_seq bigint,
    DROP CONSTRAINT ck_push_jobs_target,
    ADD CONSTRAINT ck_push_jobs_target CHECK (
        num_nonnulls(message_id, membership_seq, event_id) = 1
        AND (membership_id IS NULL) = (event_id IS NOT NULL)
        AND (membership_seq IS NULL OR membership_seq > 0)
    ),
    ADD CONSTRAINT uq_push_jobs_device_id_membership_id_membership_seq
        UNIQUE (device_id, membership_id, membership_seq);

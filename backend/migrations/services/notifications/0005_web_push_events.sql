-- A timestamp is the current opt-in boundary. A delayed command from an
-- earlier opt-in period must not wake a newly enabled category.
-- All four NULL on a Web row means a pre-0005 registration: ordinary
-- notifications from bound_at, no calls. This also covers old writers.
ALTER TABLE push_devices
    ADD COLUMN web_message_since timestamptz,
    ADD COLUMN web_membership_since timestamptz,
    ADD COLUMN web_security_since timestamptz,
    ADD COLUMN web_call_since timestamptz,
    ADD CONSTRAINT ck_push_devices_web_events CHECK (
        channel = 'web' OR
        num_nonnulls(web_message_since, web_membership_since, web_security_since, web_call_since) = 0
    );

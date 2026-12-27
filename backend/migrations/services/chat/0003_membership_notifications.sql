-- Leave earlier events and role changes unclassified. The subject's membership
-- moves from memberships to membership_history when it ends.
ALTER TABLE chat_events
    ADD COLUMN membership_action varchar(8),
    ADD COLUMN subject_membership_id uuid,
    ADD CONSTRAINT ck_chat_events_membership CHECK (
        (membership_action IS NULL AND subject_membership_id IS NULL) OR
        (kind = 'membership.changed' AND membership_action IS NOT NULL
            AND membership_action IN ('joined', 'removed') AND subject_membership_id IS NOT NULL)
    );

CREATE INDEX ix_chat_events_joined ON chat_events (chat_id, entity_id, seq)
    WHERE membership_action = 'joined';

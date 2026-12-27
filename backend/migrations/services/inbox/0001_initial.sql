-- Only derived counters. The owner of a chat validates membership and both cursors on every read.
CREATE TABLE inbox_counts (
    account_id uuid NOT NULL,
    chat_id uuid NOT NULL,
    membership_id uuid NOT NULL,
    last_event_seq bigint NOT NULL,
    last_read_seq bigint NOT NULL,
    unread_count bigint NOT NULL,
    cached_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT pk_inbox_counts PRIMARY KEY (account_id, chat_id, membership_id),
    CONSTRAINT ck_inbox_counts_cursors CHECK (
        last_read_seq >= 0 AND last_event_seq >= last_read_seq
        AND unread_count BETWEEN 0 AND last_event_seq - last_read_seq
    )
);
CREATE INDEX ix_inbox_counts_cached_at ON inbox_counts (cached_at);

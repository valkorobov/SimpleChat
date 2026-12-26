ALTER TABLE messages
    ADD COLUMN reply_to_message_id uuid
        CONSTRAINT fk_messages_reply_to_message_id_messages REFERENCES messages(id);

CREATE INDEX ix_messages_reply_to_message_id ON messages (reply_to_message_id)
    WHERE reply_to_message_id IS NOT NULL;

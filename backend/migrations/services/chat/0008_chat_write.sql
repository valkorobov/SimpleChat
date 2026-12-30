-- The Chat publisher selects only rows owned by sc_chat. Both explicit
-- inserts and the existing notification/media triggers use this default.
ALTER TABLE service_outbox ALTER COLUMN owner SET DEFAULT
    CASE WHEN CURRENT_USER='sc_chat_write' THEN 'sc_chat' ELSE CURRENT_USER END;

-- A dump must be restorable before the optional login exists. Bind by
-- CURRENT_USER, without a TO clause naming a role on the source cluster.
ALTER POLICY per_service ON service_outbox
    USING (CURRENT_USER <> 'sc_chat_write' AND owner=CURRENT_USER)
    WITH CHECK (CURRENT_USER <> 'sc_chat_write' AND owner=CURRENT_USER);
CREATE POLICY chat_write_insert ON service_outbox FOR INSERT
    WITH CHECK (CURRENT_USER='sc_chat_write' AND owner='sc_chat' AND (
        (topic='chat.events.v1' AND kind IN ('chat.changed', 'user.changed'))
        OR (topic='notification.commands.v1' AND kind='push.message')
        OR (topic='media.commands.v1' AND kind IN ('media.copy', 'media.delete'))
    ));

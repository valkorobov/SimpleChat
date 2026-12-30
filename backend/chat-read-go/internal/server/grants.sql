WITH relations AS (
        SELECT oid, relname IN ('chats', 'direct_chats', 'memberships', 'user_blocks', 'read_receipts', 'chat_profiles', 'messages', 'message_reactions', 'media_assets', 'chat_events', 'chat_event_floors') AS allowed
        FROM pg_class WHERE relnamespace='public'::regnamespace
                        AND relkind IN ('r','p','v','m','f')
    )
    SELECT has_schema_privilege('sc_chat_read', 'public', 'USAGE')
       AND NOT has_schema_privilege('sc_chat_read', 'public', 'CREATE')
       AND NOT has_database_privilege('sc_chat_read', current_database(), 'CREATE,TEMP')
       AND (SELECT count(*) FROM relations WHERE allowed) = 11
       AND NOT EXISTS (
           SELECT FROM relations
           WHERE has_table_privilege('sc_chat_read', oid, 'SELECT') != allowed
              OR (NOT allowed AND has_any_column_privilege('sc_chat_read', oid, 'SELECT'))
              OR has_any_column_privilege('sc_chat_read', oid, 'INSERT,UPDATE,REFERENCES')
              OR has_table_privilege('sc_chat_read', oid, 'DELETE,TRUNCATE,TRIGGER,MAINTAIN')
       )

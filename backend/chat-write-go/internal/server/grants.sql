WITH relations AS (
    SELECT oid, relname, relrowsecurity,
           relname IN ('chats', 'direct_chats', 'memberships', 'user_blocks',
                       'chat_profiles', 'messages', 'message_reactions', 'media_assets',
                       'chat_events', 'chat_event_floors') AS readable,
           relname IN ('chat_profiles', 'messages', 'message_reactions', 'media_assets',
                       'chat_events') AS insertable,
           relname IN ('chat_profiles', 'messages', 'media_assets') AS updatable
    FROM pg_class WHERE relnamespace='public'::regnamespace AND relkind IN ('r','p','v','m','f')
)
SELECT has_schema_privilege('sc_chat_write', 'public', 'USAGE')
   AND NOT has_schema_privilege('sc_chat_write', 'public', 'CREATE')
   AND NOT has_database_privilege('sc_chat_write', current_database(), 'CREATE,TEMP')
   AND (SELECT count(*) FROM relations WHERE readable) = 10
   AND EXISTS (SELECT FROM relations r JOIN pg_policy p ON p.polrelid=r.oid
               WHERE r.relname='service_outbox' AND r.relrowsecurity AND p.polname='chat_write_insert')
   AND NOT EXISTS (
       SELECT FROM relations
       WHERE has_table_privilege('sc_chat_write', oid, 'SELECT') != readable
          OR (NOT readable AND has_any_column_privilege('sc_chat_write', oid, 'SELECT'))
          OR has_table_privilege('sc_chat_write', oid, 'DELETE') != (relname='message_reactions')
          OR has_table_privilege('sc_chat_write', oid, 'TRUNCATE,TRIGGER,MAINTAIN')
          OR has_any_column_privilege('sc_chat_write', oid, 'REFERENCES')
   )
   AND NOT EXISTS (
       SELECT FROM relations r JOIN pg_attribute a ON r.oid=a.attrelid
       WHERE a.attnum>0 AND NOT a.attisdropped AND (
           has_column_privilege('sc_chat_write', r.oid, a.attnum, 'INSERT') !=
               (r.insertable OR (r.relname='service_outbox' AND a.attname IN ('topic','key','kind','payload')))
           OR has_column_privilege('sc_chat_write', r.oid, a.attnum, 'UPDATE') !=
               (r.updatable OR (r.relname='chats' AND a.attname='last_event_seq')
                            OR (r.relname='memberships' AND a.attname='hidden'))
       )
   )

WITH relations AS (
    SELECT oid, relname FROM pg_class
    WHERE relnamespace='public'::regnamespace AND relkind IN ('r','p','v','m','f')
), columns AS (
    SELECT r.oid, a.attnum,
           CASE r.relname
             WHEN 'sessions' THEN a.attname IN ('id','account_id','client','created_at',
                 'last_user_activity_at','generation','access_hash','access_expires_at',
                 'revoked_at','restricted_until')
             WHEN 'security_events' THEN a.attname IN ('id','account_id','kind','created_at',
                 'count','important','superseded')
             WHEN 'security_preferences' THEN a.attname IN ('account_id','last_read_id')
             ELSE false
           END AS readable,
           r.relname='sessions' AND a.attname IN ('last_user_activity_at','ip','region') AS writable
    FROM relations r JOIN pg_attribute a ON r.oid=a.attrelid
    WHERE a.attnum>0 AND NOT a.attisdropped
)
SELECT current_database()='identity_db'
   AND EXISTS (
       SELECT FROM pg_roles WHERE rolname='sc_session' AND rolcanlogin
         AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
         AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member=pg_roles.oid)
   )
   AND has_database_privilege('sc_session', current_database(), 'CONNECT')
   AND NOT has_database_privilege('sc_session', current_database(), 'CREATE,TEMP')
   AND has_schema_privilege('sc_session', 'public', 'USAGE')
   AND NOT has_schema_privilege('sc_session', 'public', 'CREATE')
   AND NOT EXISTS (
       SELECT FROM relations
       WHERE has_table_privilege('sc_session', oid, 'SELECT,UPDATE,DELETE,TRUNCATE,TRIGGER,MAINTAIN')
          OR has_any_column_privilege('sc_session', oid, 'INSERT,REFERENCES')
   )
   AND NOT EXISTS (
       SELECT FROM pg_class WHERE relnamespace='public'::regnamespace
         AND CASE WHEN relkind='S'
             THEN has_sequence_privilege('sc_session', oid, 'USAGE,SELECT,UPDATE')
             ELSE false END
   )
   AND (SELECT count(*) FROM columns WHERE readable)=19
   AND (SELECT count(*) FROM columns WHERE writable)=3
   AND NOT EXISTS (
       SELECT FROM columns
       WHERE has_column_privilege('sc_session', oid, attnum, 'SELECT') != readable
          OR has_column_privilege('sc_session', oid, attnum, 'UPDATE') != writable
   )

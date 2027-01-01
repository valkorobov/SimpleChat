-- Sections marked with @ are selected by archive.py for each database owner.
-- Executed after the dump, before COMMIT. No application may use the isolated
-- target until both this transaction and the subsequent object readback succeed.
-- @identity chat
SET LOCAL search_path = pg_catalog, public;
CREATE TEMP TABLE restore_policy ON COMMIT DROP AS
SELECT convert_from(decode('__ACCESS__', 'base64'), 'UTF8')::jsonb AS data;

CREATE TEMP TABLE current_accounts ON COMMIT DROP AS
SELECT x.* FROM restore_policy,
jsonb_to_recordset(data->'accounts') AS x(id uuid, version integer, totp_step integer, is_admin boolean, codes integer);
CREATE UNIQUE INDEX ON current_accounts(id);

-- @identity
-- Archives created before profile editing have no registry. A registry always
-- requires a matching independent proof, including for an empty database.
SET LOCAL TIME ZONE 'UTC';
DO $profiles$
DECLARE
    cutoff timestamptz;
    expected jsonb;
    actual jsonb;
BEGIN
    SELECT (data->>'profile_cutoff')::timestamptz, data->'profile_ledger'
        INTO cutoff, expected FROM restore_policy;
    IF to_regclass('public.username_claims') IS NOT NULL THEN
        PERFORM sc_verify_usernames();
        actual := (__PROFILE_LEDGER__);
        IF cutoff IS NULL OR expected IS DISTINCT FROM coalesce(actual, '{}'::jsonb) THEN
            RAISE EXCEPTION 'Stale profile ownership or version';
        END IF;
    ELSIF expected IS NOT NULL THEN
        RAISE EXCEPTION 'Missing profile registry';
    END IF;
END
$profiles$;

-- Do not restore a previous password, lost key, admin privilege or spent code.
-- A newer PITR point is required if the authentication state has diverged.
DO $guard$
BEGIN
    IF EXISTS (
        SELECT 1 FROM accounts a LEFT JOIN current_accounts n USING (id)
        LEFT JOIN recovery_codes c ON c.account_id = a.id AND c.session_id IS NULL
        WHERE n.id IS NULL OR a.security_version <> n.version OR a.is_admin <> n.is_admin
            OR coalesce(cardinality(c.hashes),0) <> n.codes
    ) THEN RAISE EXCEPTION 'Stale account state'; END IF;
END
$guard$;
UPDATE accounts a SET totp_step = greatest(a.totp_step,n.totp_step)
FROM current_accounts n WHERE a.id=n.id;
UPDATE auth_keys k SET counter=greatest(k.counter,n.counter)
FROM restore_policy,jsonb_to_recordset(data->'keys') AS n(id uuid,counter bigint)
WHERE n.id=k.id;

-- @notifications
TRUNCATE public.push_jobs, public.push_devices;
DO $devices$
BEGIN
    IF to_regclass('public.voip_devices') IS NOT NULL THEN
        TRUNCATE public.voip_devices;
    END IF;
    IF to_regclass('public.web_push_state') IS NOT NULL THEN
        TRUNCATE public.web_push_state;
    END IF;
    IF to_regclass('public.call_activities') IS NOT NULL THEN
        TRUNCATE public.call_activities;
    END IF;
END
$devices$;
-- @identity
DELETE FROM recovery_requests;
DELETE FROM recovery_codes WHERE session_id IS NOT NULL;
DELETE FROM auth_challenges;
DELETE FROM approval_requests;
DELETE FROM sessions;
-- @identity chat
-- Discard pending fanout to the sessions and installations just purged. Keep
-- other producers' pending work and the consumer deduplication history intact.
-- Older logical snapshots predate the service mailboxes (revision 0015).
DO $queue$
BEGIN
    IF to_regclass('public.service_outbox') IS NOT NULL THEN
        DELETE FROM service_outbox
        WHERE topic = 'notification.commands.v1'
           OR (topic = 'identity.events.v1' AND kind = 'session.revoked');
    END IF;
END
$queue$;
-- @identity
-- Validate the original counters before releasing any reservation. Never
-- re-enable a grant, resume issuance or return spent places from an old dump.
DO $invitations$
DECLARE
    expected jsonb;
    actual jsonb;
BEGIN
    SELECT data->'invite_ledger' INTO expected FROM restore_policy;
    IF to_regclass('public.invite_policy') IS NOT NULL THEN
        PERFORM sc_verify_invites();
        actual := (__INVITE_LEDGER__);
        IF actual IS NULL OR expected IS DISTINCT FROM actual THEN
            RAISE EXCEPTION 'Stale invitation authority or consumption';
        END IF;
        WITH revoked AS (
            UPDATE invites SET revoked_at=now()
            WHERE revoked_at IS NULL AND expires_at>now() AND uses<max_uses
            RETURNING id, issuer_id
        )
        INSERT INTO invite_audit(id, created_at, actor_id, target_id, invite_id, action, details)
        SELECT gen_random_uuid(), now(), NULL, issuer_id, id, 'revoked', '{"reason":"restore"}'
        FROM revoked;
    ELSIF expected IS NOT NULL THEN
        RAISE EXCEPTION 'Missing invitation policy';
    ELSE
        -- Pre-delegation archives have neither a policy nor an audit table.
        UPDATE invites SET revoked_at=now()
        WHERE revoked_at IS NULL AND expires_at>now() AND uses<max_uses;
    END IF;
END
$invitations$;
DELETE FROM security_events WHERE created_at<now()-interval '90 days';

-- @chat
-- A previous job or result must never become visible on a restored server.
DO $transcriptions$
BEGIN
    IF to_regclass('public.voice_transcriptions') IS NOT NULL THEN
        TRUNCATE public.voice_transcriptions;
    END IF;
END
$transcriptions$;

UPDATE group_invites SET resolved_at=now() WHERE resolved_at IS NULL;
CREATE TEMP TABLE current_members ON COMMIT DROP AS
SELECT m.* FROM restore_policy,
jsonb_to_recordset(data->'members') AS m(id uuid,chat_id uuid,account_id uuid,role text,muted boolean,hidden boolean,archived boolean);
CREATE UNIQUE INDEX ON current_members(id);

-- A changed group owner or closed group requires a newer snapshot. Keep the
-- group closed in this copy. No new memberships or promotions are granted.
UPDATE chats c SET closed_at=now()
WHERE kind='group' AND closed_at IS NULL AND NOT EXISTS (
    SELECT 1 FROM memberships m JOIN current_members n USING(id,account_id,chat_id)
    WHERE m.chat_id=c.id AND m.role='owner' AND n.role='owner'
);
DELETE FROM memberships m WHERE NOT EXISTS (
    SELECT 1 FROM current_members n JOIN chats c ON c.id=n.chat_id
    WHERE n.id=m.id AND n.chat_id=m.chat_id AND n.account_id=m.account_id AND c.closed_at IS NULL
);
UPDATE memberships m SET
    role=CASE WHEN n.role='member' THEN 'member' ELSE m.role END,
    muted=n.muted, hidden=n.hidden, archived=n.archived, pinned_at=NULL
FROM current_members n WHERE m.id=n.id AND
    (m.role<>n.role OR m.muted<>n.muted OR m.hidden<>n.hidden OR m.archived<>n.archived);
INSERT INTO user_blocks (blocker_id,blocked_id,created_at)
SELECT n.blocker_id,n.blocked_id,now() FROM restore_policy,
jsonb_to_recordset(data->'blocks') AS n(blocker_id uuid,blocked_id uuid)
JOIN __ACCOUNT_TABLE__ a ON n.blocker_id=a.id JOIN __ACCOUNT_TABLE__ b ON n.blocked_id=b.id
ON CONFLICT DO NOTHING;

CREATE TEMP TABLE current_messages ON COMMIT DROP AS
SELECT m.* FROM restore_policy,jsonb_to_recordset(data->'messages') AS m(id uuid,version integer);
CREATE UNIQUE INDEX ON current_messages(id);
CREATE TEMP TABLE current_assets ON COMMIT DROP AS
SELECT a.* FROM restore_policy,jsonb_to_recordset(data->'assets') AS a(id uuid);
CREATE UNIQUE INDEX ON current_assets(id);

-- Prefer a tombstone to exposing a pre-edit version. The original deduplication
-- key stays in place. Skip uploading any object or preview no longer authorized.
UPDATE messages m SET deleted_at=now(), text='', mentions='[]', sticker_id=NULL,
    asset_id=NULL, content_version=content_version+1
WHERE deleted_at IS NULL AND (
    NOT EXISTS (SELECT 1 FROM current_messages n WHERE n.id=m.id AND n.version=m.content_version)
    OR EXISTS (SELECT 1 FROM chats c WHERE c.id=m.chat_id AND c.closed_at IS NOT NULL)
    OR (asset_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM current_assets a WHERE a.id=m.asset_id))
);
-- Older dumps have no forwarding columns. Restore runs before schema upgrades.
DO $forwards$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid='messages'::regclass
               AND attname='forward_author' AND NOT attisdropped) THEN
        UPDATE messages SET forward_author=NULL, origin_chat=NULL, origin_message=NULL, origin_title=NULL
        WHERE deleted_at IS NOT NULL AND forward_author IS NOT NULL;
        DELETE FROM service_outbox WHERE topic='media.commands.v1' AND kind='media.copy';
        UPDATE media_assets SET copy_from=NULL WHERE copy_from IS NOT NULL;
    END IF;
END
$forwards$;
DELETE FROM message_reactions r USING messages m WHERE r.message_id=m.id AND m.deleted_at IS NOT NULL;
UPDATE media_assets a SET status='expired', removed=true, input_removed=true, lease=NULL
WHERE status<>'attached' OR NOT EXISTS (SELECT 1 FROM current_assets n WHERE n.id=a.id)
    OR (a.message_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.asset_id=a.id))
    OR EXISTS (SELECT 1 FROM chats c WHERE c.id=a.chat_id AND c.closed_at IS NOT NULL);

-- Old deltas must not overwrite the reconciled snapshot.
DELETE FROM chat_events;
INSERT INTO chat_event_floors (chat_id,floor) SELECT id,last_event_seq FROM chats WHERE last_event_seq>0
ON CONFLICT (chat_id) DO UPDATE SET floor=EXCLUDED.floor;

-- @media
-- A restore never resumes an unpublished copy from the old bucket.
DO $copies$
BEGIN
    IF to_regclass('public.media_jobs') IS NOT NULL THEN
        DELETE FROM public.media_jobs WHERE kind='media.copy';
    END IF;
END
$copies$;

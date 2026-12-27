-- Existing invitation IDs, code hashes and redemption history stay valid.
ALTER TABLE invites ADD COLUMN request_id uuid;
CREATE UNIQUE INDEX uq_invites_request ON invites(issuer_id, request_id)
    WHERE request_id IS NOT NULL;
CREATE INDEX ix_invites_active ON invites(issuer_id, expires_at)
    WHERE revoked_at IS NULL AND uses < max_uses;
CREATE INDEX ix_invites_history ON invites(created_at, id);
CREATE INDEX ix_invites_by_issuer ON invites(issuer_id, created_at, id);
CREATE INDEX ix_invite_redemptions_history ON invite_redemptions(invite_id, redeemed_at, account_id);

CREATE TABLE invite_policy (
    id integer PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    issuance_enabled boolean NOT NULL DEFAULT true,
    version bigint NOT NULL DEFAULT 1 CHECK (version > 0)
);
INSERT INTO invite_policy DEFAULT VALUES;

-- Revocation retains the same row, including its non-renewable used count.
CREATE TABLE invite_grants (
    account_id uuid PRIMARY KEY REFERENCES accounts(id),
    enabled boolean NOT NULL,
    quota integer NOT NULL CHECK (quota >= 0),
    used integer NOT NULL DEFAULT 0 CHECK (used BETWEEN 0 AND quota),
    version bigint NOT NULL DEFAULT 1 CHECK (version > 0),
    updated_at timestamptz NOT NULL
);
CREATE INDEX ix_invite_grants_history ON invite_grants(updated_at, account_id);

CREATE TABLE invite_audit (
    id uuid PRIMARY KEY,
    created_at timestamptz NOT NULL,
    actor_id uuid REFERENCES accounts(id),
    target_id uuid REFERENCES accounts(id),
    invite_id uuid REFERENCES invites(id),
    action varchar(32) NOT NULL,
    details jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX ix_invite_audit_history ON invite_audit(created_at, id);

CREATE FUNCTION sc_verify_invites() RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    bad_id uuid;
BEGIN
    IF NOT EXISTS (SELECT FROM invite_policy WHERE id = 1) THEN
        RAISE EXCEPTION 'Missing invite policy';
    END IF;
    SELECT i.id INTO bad_id FROM invites i
        LEFT JOIN invite_redemptions r ON i.id = r.invite_id
        GROUP BY i.id HAVING i.uses <> count(r.account_id) LIMIT 1;
    IF FOUND THEN
        RAISE EXCEPTION 'Invite redemption count mismatch for %', bad_id;
    END IF;
    WITH usage AS (
        SELECT issuer_id AS account_id, sum(uses) AS spent,
            coalesce(sum(max_uses - uses) FILTER (
                WHERE revoked_at IS NULL AND expires_at > now()), 0) AS reserved
        FROM invites GROUP BY issuer_id
    )
    SELECT a.id INTO bad_id FROM accounts a
        LEFT JOIN invite_grants g ON g.account_id = a.id
        LEFT JOIN usage u ON u.account_id = a.id
        WHERE (a.is_admin AND g.account_id IS NOT NULL) OR
              (NOT a.is_admin AND (
                  coalesce(g.used,0) <> coalesce(u.spent,0)
                  OR coalesce(u.reserved,0) >
                     CASE WHEN g.enabled THEN g.quota - g.used ELSE 0 END
              )) LIMIT 1;
    IF FOUND THEN
        RAISE EXCEPTION 'Invite grant mismatch for %', bad_id;
    END IF;
END $$;
SELECT sc_verify_invites();

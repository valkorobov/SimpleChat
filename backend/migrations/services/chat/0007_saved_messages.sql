ALTER TABLE chats
    ADD COLUMN saved_owner_id uuid,
    ADD CONSTRAINT ck_chats_saved_owner CHECK ((kind='saved') = (saved_owner_id IS NOT NULL));
CREATE UNIQUE INDEX uq_chats_saved_owner ON chats(saved_owner_id) WHERE saved_owner_id IS NOT NULL;

-- Only the permanent member can access this chat, even through projections
-- which read memberships without going through Chat's HTTP handlers.
CREATE FUNCTION check_saved_membership() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM chats WHERE id=NEW.chat_id AND kind='saved'
               AND (saved_owner_id <> NEW.account_id OR NEW.role <> 'member' OR NEW.hidden OR NEW.muted))
    THEN RAISE EXCEPTION 'Invalid saved membership' USING ERRCODE='23514'; END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER saved_membership BEFORE INSERT OR UPDATE OF account_id,chat_id,role,hidden,muted
ON memberships FOR EACH ROW EXECUTE FUNCTION check_saved_membership();

CREATE FUNCTION protect_chat_owner() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.saved_owner_id IS DISTINCT FROM NEW.saved_owner_id
    THEN RAISE EXCEPTION 'Saved owner cannot change' USING ERRCODE='23514'; END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER saved_owner BEFORE UPDATE OF saved_owner_id ON chats
FOR EACH ROW EXECUTE FUNCTION protect_chat_owner();

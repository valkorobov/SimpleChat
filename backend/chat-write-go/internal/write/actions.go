package write

import (
	"errors"
	"slices"

	"github.com/jackc/pgx/v5"

	"simplechat/chat-read/shared"
)

type currentMessage struct {
	sender, kind, text, asset string
	mentions                  []Mention
	version                   int
	deleted, forwarded        bool
}

func (o *operation) target() (currentMessage, error) {
	var m currentMessage
	err := o.tx.QueryRow(o.ctx, "SELECT chat_id::text FROM messages WHERE id=$1", o.MessageID).Scan(&o.ChatID)
	if errors.Is(err, pgx.ErrNoRows) {
		return m, shared.Fail(404, "message_not_found")
	}
	if err != nil {
		return m, err
	}
	if err := o.lockChats(false); err != nil {
		return m, err
	}
	err = o.tx.QueryRow(o.ctx, `SELECT sender_id::text,kind,text,COALESCE(asset_id::text,''),mentions,
		content_version,deleted_at IS NOT NULL,forward_author IS NOT NULL FROM messages
		WHERE id=$1 AND chat_id=$2`, o.MessageID, o.ChatID).Scan(&m.sender, &m.kind, &m.text, &m.asset, &m.mentions, &m.version, &m.deleted, &m.forwarded)
	if errors.Is(err, pgx.ErrNoRows) {
		return m, shared.Fail(404, "message_not_found")
	}
	return m, err
}

func (o *operation) mutate() error {
	m, err := o.target()
	if err != nil {
		return err
	}
	switch o.Op {
	case "edit":
		return o.edit(m)
	case "delete":
		return o.remove(m)
	default:
		return o.react(m)
	}
}

func (o *operation) edit(m currentMessage) error {
	if m.sender != o.Actor {
		return shared.Fail(403, "forbidden")
	}
	if o.access.blocked {
		return shared.Fail(403, "blocked")
	}
	if m.deleted {
		return shared.Fail(409, "message_deleted")
	}
	if m.forwarded || m.kind == "sticker" || m.kind == "voice" || o.IsCaption != (m.kind != "text") || o.IsCaption && len(o.Mentions) > 0 {
		return shared.Fail(422, "invalid_edit")
	}
	if o.Version != m.version {
		return o.view(409)
	}
	value, err := normalize(o.Text, o.IsCaption)
	if err != nil {
		return err
	}
	o.Text = value
	if err := o.checkMentions(m.text, m.mentions); err != nil {
		return err
	}
	if o.Text == m.text && slices.Equal(o.Mentions, m.mentions) {
		return o.view(200)
	}
	seq, err := o.advance(false)
	if err != nil {
		return err
	}
	_, err = o.tx.Exec(o.ctx, `UPDATE messages SET text=$2,mentions=$3,edited_at=clock_timestamp(),
		content_version=content_version+1,updated_seq=$4 WHERE id=$1`, o.MessageID, o.Text, o.Mentions, seq)
	if err != nil {
		return err
	}
	return o.changed(seq, "message.edited", 200)
}

func (o *operation) mayDelete(sender string) (bool, error) {
	if sender == o.Actor {
		return true, nil
	}
	if !o.access.group {
		return false, nil
	}
	switch o.access.role {
	case "owner":
		return true, nil
	case "admin":
		// A departed sender has the same moderation rules as a member.
		var protected bool
		err := o.tx.QueryRow(o.ctx, `SELECT EXISTS(SELECT FROM memberships
			WHERE chat_id=$1 AND account_id=$2 AND role<>'member')`, o.ChatID, sender).Scan(&protected)
		return !protected, err
	default:
		return false, nil
	}
}

func (o *operation) remove(m currentMessage) error {
	ok, err := o.mayDelete(m.sender)
	if err != nil {
		return err
	}
	if !ok {
		return shared.Fail(403, "forbidden")
	}
	if m.deleted {
		return o.view(200)
	}
	if m.asset != "" {
		if _, err := o.tx.Exec(o.ctx, `UPDATE media_assets SET status='expired',available_at=clock_timestamp() WHERE id=$1`, m.asset); err != nil {
			return err
		}
	}
	seq, err := o.advance(false)
	if err != nil {
		return err
	}
	_, err = o.tx.Exec(o.ctx, `WITH removed AS (DELETE FROM message_reactions WHERE message_id=$1)
		UPDATE messages SET text='',mentions='[]',asset_id=NULL,sticker_id=NULL,
			reply_to_message_id=NULL,forward_author=NULL,origin_chat=NULL,origin_message=NULL,
			origin_title=NULL,edited_at=NULL,deleted_at=clock_timestamp(),deleted_by=$2,
			deleted_membership_id=$3,content_version=content_version+1,updated_seq=$4
			WHERE id=$1`, o.MessageID, o.Actor, o.MembershipID, seq)
	if err != nil {
		return err
	}
	return o.changed(seq, "message.deleted", 200)
}

func (o *operation) react(m currentMessage) error {
	on := o.Op == "react"
	if o.access.blocked && on {
		return shared.Fail(403, "blocked")
	}
	if m.deleted {
		return shared.Fail(409, "message_deleted")
	}
	sql := "DELETE FROM message_reactions WHERE message_id=$1 AND account_id=$2 AND emoji_id=$3"
	if on {
		sql = "INSERT INTO message_reactions(message_id,account_id,emoji_id) VALUES($1,$2,$3) ON CONFLICT DO NOTHING"
	}
	tag, err := o.tx.Exec(o.ctx, sql, o.MessageID, o.Actor, o.Emoji)
	if err != nil {
		return err
	}
	if tag.RowsAffected() == 0 {
		return o.view(200)
	}
	seq, err := o.advance(false)
	if err != nil {
		return err
	}
	if _, err := o.tx.Exec(o.ctx, "UPDATE messages SET updated_seq=$2 WHERE id=$1", o.MessageID, seq); err != nil {
		return err
	}
	return o.changed(seq, "reaction.changed", 200)
}

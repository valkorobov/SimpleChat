package write

import (
	"bytes"
	"errors"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"

	"simplechat/chat-read/shared"
)

var errCollision = errors.New("concurrent client message id")

// receipt serializes all uses of (sender_id, client_message_id), even across
// chats and during Media's asynchronous copy. Never return a previous message
// until current access has been validated by lockChats.
func (o *operation) receipt() (bool, error) {
	if o.access.blocked {
		return false, shared.Fail(403, "blocked")
	}
	b := &pgx.Batch{}
	b.Queue("SELECT pg_advisory_xact_lock(hashtextextended($1,1))", o.Actor+":"+o.ClientID)
	b.Queue(`SELECT COALESCE(m.id::text,''), COALESCE(m.chat_id::text,''), m.submission_digest, a.forward_digest
		FROM (VALUES(1)) anchor
		LEFT JOIN messages m ON m.sender_id=$1 AND m.client_message_id=$2
		LEFT JOIN media_assets a ON a.owner_id=$1 AND a.forward_key=$2`, o.Actor, o.ClientID)
	results := o.tx.SendBatch(o.stage("receipt"), b)
	defer results.Close()
	if _, err := results.Exec(); err != nil {
		return false, err
	}
	var id, chat string
	var digest, pending []byte
	if err := results.QueryRow().Scan(&id, &chat, &digest, &pending); err != nil {
		return false, err
	}
	if err := results.Close(); err != nil {
		return false, err
	}
	if pending != nil && !bytes.Equal(o.digest, pending) || id != "" && (o.ChatID != chat || !bytes.Equal(o.digest, digest)) {
		return false, shared.Fail(409, "idempotency_conflict")
	}
	if id == "" {
		return false, nil
	}
	o.MessageID = id
	return true, o.view(200)
}

type origin struct {
	author, chat, message, title *string
}

func (o *operation) send() error {
	if err := o.lockChats(o.Kind == "forward"); err != nil {
		return err
	}
	if found, err := o.receipt(); found || err != nil {
		return err
	}
	o.MessageID = uuid.NewString()
	var source origin
	if o.Kind == "forward" {
		if err := o.forward(&source); err != nil {
			return err
		}
		if o.result.status == 202 {
			return nil
		}
	} else {
		if o.ReplyID != "" {
			var deleted bool
			err := o.tx.QueryRow(o.ctx, "SELECT deleted_at IS NOT NULL FROM messages WHERE chat_id=$1 AND id=$2", o.ChatID, o.ReplyID).Scan(&deleted)
			if errors.Is(err, pgx.ErrNoRows) {
				return shared.Fail(404, "message_not_found")
			}
			if err != nil {
				return err
			}
			if deleted {
				return shared.Fail(409, "reply_target_deleted")
			}
		}
		if err := o.checkMentions("", nil); err != nil {
			return err
		}
		switch o.Kind {
		case "sticker":
			if !activeSticker(o.StickerID) {
				return shared.Fail(404, "sticker_not_found")
			}
		case "text":
		default:
			if err := o.attach(); err != nil {
				return err
			}
		}
	}

	seq, err := o.advance(true)
	if err != nil {
		return err
	}
	tag, err := o.tx.Exec(o.stage("insert"), `
		INSERT INTO messages (
			id, chat_id, sender_id, client_message_id, submission_digest, reply_to_message_id,
			forward_author, origin_chat, origin_message, origin_title, kind, asset_id,
			sticker_id, text, mentions, created_seq, updated_seq, content_version, created_at
		) VALUES (
			$1,$2,$3,$4,$5,NULLIF($6::text,'')::uuid,$7,$8::text::uuid,$9::text::uuid,$10,$11,NULLIF($12::text,'')::uuid,
			NULLIF($13::text,''),$14,$15,$16,$16,1,clock_timestamp()
		) ON CONFLICT(sender_id,client_message_id) DO NOTHING`,
		o.MessageID, o.ChatID, o.Actor, o.ClientID, o.digest, o.ReplyID,
		source.author, source.chat, source.message, source.title, o.Kind, o.AssetID, o.StickerID, o.Text, o.Mentions, seq)
	if err != nil {
		return err
	}
	if tag.RowsAffected() != 1 {
		return errCollision
	}
	return o.changed(seq, "message.created", 201)
}

func (o *operation) attach() error {
	var matches, ready bool
	err := o.tx.QueryRow(o.ctx, `
		SELECT membership_id IS NOT DISTINCT FROM $2::uuid,
		       status='ready' AND created_at>clock_timestamp()-interval '24 hours'
		FROM media_assets
		WHERE id=$1 AND owner_id=$3 AND chat_id=$4 AND kind=$5 AND forward_key IS NULL FOR UPDATE`,
		o.AssetID, o.MembershipID, o.Actor, o.ChatID, o.Kind).Scan(&matches, &ready)
	if errors.Is(err, pgx.ErrNoRows) {
		return shared.Fail(404, "asset_not_found")
	}
	if err != nil {
		return err
	}
	if !matches {
		return shared.Fail(409, "stale_membership")
	}
	if !ready {
		return shared.Fail(409, "asset_not_ready")
	}
	_, err = o.tx.Exec(o.ctx, `UPDATE media_assets SET status='attached',message_id=$2 WHERE id=$1`, o.AssetID, o.MessageID)
	return err
}

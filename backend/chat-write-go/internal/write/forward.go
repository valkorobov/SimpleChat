package write

import (
	"bytes"
	"errors"
	"os"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"

	"simplechat/chat-read/shared"
)

// A committed forward may be retried after the source has disappeared. Only
// authorize the destination in this short transaction. If no receipt exists,
// the publication transaction locks both chats and checks the key again.
func (o *operation) forwardReceipt() error {
	var exists bool
	err := o.tx.QueryRow(o.ctx, "SELECT EXISTS(SELECT FROM messages WHERE sender_id=$1 AND client_message_id=$2)", o.Actor, o.ClientID).Scan(&exists)
	if err != nil || !exists {
		return err
	}
	if err := o.lockChats(false); err != nil {
		return err
	}
	_, err = o.receipt()
	return err
}

func (o *operation) forward(source *origin) error {
	if os.Getenv("SIMPLECHAT_FORWARDING") != "1" {
		return shared.Fail(403, "forward_disabled")
	}
	mid, _, group, blocked, err := shared.Access(o.ctx, o.tx, o.Actor, o.SourceChatID)
	if err != nil {
		var app *shared.Error
		if errors.As(err, &app) && app.Status == 404 {
			return shared.Fail(404, "message_not_found")
		}
		return err
	}
	if blocked || mid != o.SourceMembershipID {
		return shared.Fail(404, "message_not_found")
	}

	var version int
	var asset string
	var name, title *string
	err = o.tx.QueryRow(o.ctx, `SELECT m.kind,m.text,COALESCE(m.sticker_id,''),COALESCE(m.asset_id::text,''),
			m.content_version,m.forward_author,m.origin_chat::text,m.origin_message::text,m.origin_title,
			p.display_name,c.title
		FROM messages m JOIN chats c ON c.id=m.chat_id
		LEFT JOIN chat_profiles p ON p.account_id=m.sender_id
		WHERE m.id=$1 AND m.chat_id=$2 AND m.deleted_at IS NULL`, o.SourceMessageID, o.SourceChatID).
		Scan(&o.Kind, &o.Text, &o.StickerID, &asset, &version, &source.author, &source.chat, &source.message, &source.title, &name, &title)
	if errors.Is(err, pgx.ErrNoRows) {
		return shared.Fail(404, "message_not_found")
	}
	if err != nil {
		return err
	}
	if version != o.Version {
		return shared.Fail(409, "forward_source_changed")
	}
	if source.author == nil || *source.author == "" {
		if name == nil {
			return shared.Fail(503, "service_unavailable")
		}
		source.author = name
		if group {
			source.chat = &o.SourceChatID
			source.message = &o.SourceMessageID
			source.title = title
		}
	}
	if o.StickerID != "" && !activeSticker(o.StickerID) {
		return shared.Fail(404, "sticker_not_found")
	}
	if asset != "" {
		return o.copyAttachment(asset)
	}
	return nil
}

func (o *operation) preparing() error {
	o.result = result{202, map[string]any{"status": "preparing", "retry_after_ms": 1200}}
	return nil
}

func (o *operation) copyAttachment(asset string) error {
	var id, status, from string
	var digest []byte
	var expired bool
	err := o.tx.QueryRow(o.ctx, `SELECT id::text,status,COALESCE(copy_from::text,''),forward_digest,
			created_at<=clock_timestamp()-interval '15 minutes'
		FROM media_assets WHERE owner_id=$1 AND forward_key=$2 FOR UPDATE`,
		o.Actor, o.ClientID).Scan(&id, &status, &from, &digest, &expired)
	if errors.Is(err, pgx.ErrNoRows) {
		return o.scheduleCopy(asset)
	}
	if err != nil {
		return err
	}
	if expired || status != "ready" && status != "processing" {
		return shared.Fail(409, "forward_copy_failed")
	}
	if from != asset || !bytes.Equal(digest, o.digest) {
		return shared.Fail(409, "idempotency_conflict")
	}
	if status == "processing" {
		return o.preparing()
	}
	o.AssetID = id
	_, err = o.tx.Exec(o.ctx, `UPDATE media_assets SET status='attached',message_id=$2,copy_from=NULL,
		forward_digest=NULL,forward_key=NULL WHERE id=$1`, id, o.MessageID)
	return err
}

func (o *operation) scheduleCopy(asset string) error {
	var size int64
	err := o.tx.QueryRow(o.ctx, `SELECT content_size FROM media_assets WHERE id=$1 AND message_id=$2
		AND chat_id=$3 AND status='attached' AND content_size>0`, asset, o.SourceMessageID, o.SourceChatID).Scan(&size)
	if errors.Is(err, pgx.ErrNoRows) {
		return shared.Fail(404, "message_not_found")
	}
	if err != nil {
		return err
	}
	if _, err := o.tx.Exec(o.ctx, "SELECT pg_advisory_xact_lock(hashtextextended($1,2))", o.Actor); err != nil {
		return err
	}
	var count, total int64
	err = o.tx.QueryRow(o.ctx, `SELECT count(*),coalesce(sum(content_size),0)
		FROM media_assets WHERE owner_id=$1 AND forward_key IS NOT NULL AND status IN ('processing','ready')`, o.Actor).Scan(&count, &total)
	if err != nil {
		return err
	}
	if count >= 20 || total+size > 500*1024*1024 {
		return shared.Fail(429, "forward_limit")
	}

	id := uuid.NewString()
	tag, err := o.tx.Exec(o.ctx, `INSERT INTO media_assets (
			id,upload_id,owner_id,chat_id,membership_id,status,input_removed,removed,
			name,kind,size,mime,digest,content_type,content_size,has_preview,width,height,
			duration,waveform,created_at,available_at,forward_key,forward_digest,copy_from
		) SELECT $1,$2,$3,$4,$5,'pending',true,false,
			name,kind,size,mime,digest,content_type,content_size,has_preview,width,height,
			duration,waveform,statement_timestamp(),statement_timestamp(),$6,$7,id
		FROM media_assets WHERE id=$8 AND status='attached'`,
		id, uuid.NewString(), o.Actor, o.ChatID, o.MembershipID, o.ClientID, o.digest, asset)
	if err != nil {
		return err
	}
	if tag.RowsAffected() != 1 {
		return shared.Fail(404, "message_not_found")
	}
	// Only the status transition triggers media.copy. The original and copy
	// use distinct asset and upload identifiers throughout the Media workflow.
	_, err = o.tx.Exec(o.ctx, `WITH copy_job AS (
		UPDATE media_assets SET status='processing' WHERE id=$1
	) SELECT pg_notify('chat_write_outbox','')`, id)
	if err != nil {
		return err
	}
	return o.preparing()
}

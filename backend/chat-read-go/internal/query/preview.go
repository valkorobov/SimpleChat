package query

import (
	"context"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgtype"
)

// Only authorized rows that still need a message reach this query. The
// fixed set of array parameters keeps the statement cache independent of
// the list size. The range count runs only for a changed, non-saved chat.
const snapshotPreviews = `
SELECT c.ordinal, m.id, m.sender_id, m.kind, left(m.text, 160), m.created_at,
       m.created_seq, m.deleted_at, p.username, p.display_name,
       CASE WHEN c.count_unread THEN (
           SELECT count(*) FROM messages u WHERE u.chat_id = c.chat_id
               AND u.created_seq > c.read_seq AND u.sender_id <> $1 AND u.deleted_at IS NULL
       ) ELSE 0 END
FROM unnest($2::uuid[], $3::bigint[], $4::boolean[], $5::boolean[]) WITH ORDINALITY
     AS c(chat_id, read_seq, count_unread, is_group, ordinal)
JOIN LATERAL (
    SELECT id, sender_id, kind, text, created_at, created_seq, deleted_at
    FROM messages WHERE chat_id = c.chat_id ORDER BY created_seq DESC LIMIT 1
) m ON true
LEFT JOIN chat_profiles p ON c.is_group AND p.account_id = m.sender_id`

type previewMessage struct {
	MessageID  string  `json:"message_id"`
	SenderID   string  `json:"sender_id"`
	Text       string  `json:"text"`
	CreatedAt  string  `json:"created_at"`
	CreatedSeq int64   `json:"created_seq"`
	Author     *peer   `json:"author"`
	DeletedAt  *string `json:"deleted_at"`
}

func previewText(kind, text string, deleted bool) string {
	if deleted || text != "" {
		return text
	}
	switch kind {
	case "photo":
		return "Фото"
	case "file":
		return "Файл"
	case "video":
		return "Видео"
	case "voice":
		return "Голосовое сообщение"
	case "sticker":
		return "Стикер"
	}
	return ""
}

func loadPreviews(ctx context.Context, tx pgx.Tx, account string, items []snapshotItem) error {
	ids := make([]pgtype.UUID, 0, len(items))
	positions := make([]int64, 0, len(items))
	counts := make([]bool, 0, len(items))
	groups := make([]bool, 0, len(items))
	targets := make([]*snapshotItem, 0, len(items))
	for i := range items {
		item := &items[i]
		if item.reusePreview {
			continue
		}
		ids = append(ids, item.id)
		positions = append(positions, item.LastReadSeq)
		counts = append(counts, !item.reuseCount && !item.Saved)
		groups = append(groups, item.Peer == nil && !item.Saved)
		targets = append(targets, item)
	}
	if len(ids) == 0 {
		return nil
	}
	rows, err := tx.Query(ctx, snapshotPreviews, account, ids, positions, counts, groups)
	if err != nil {
		return err
	}
	defer rows.Close()
	for rows.Next() {
		var n int
		var m previewMessage
		var kind string
		var created time.Time
		var deleted *time.Time
		var username, displayName *string
		var unread int64
		if err := rows.Scan(&n, &m.MessageID, &m.SenderID, &kind, &m.Text, &created, &m.CreatedSeq,
			&deleted, &username, &displayName, &unread); err != nil {
			return err
		}
		m.Text = previewText(kind, m.Text, deleted != nil)
		m.CreatedAt = Time(created)
		m.DeletedAt = snapshotTime(deleted)
		if username != nil && displayName != nil {
			m.Author = &peer{AccountID: m.SenderID, Username: *username, DisplayName: *displayName}
		}
		item := targets[n-1]
		item.LastMessage = &m
		item.UnreadCount = unread
	}
	return rows.Err()
}

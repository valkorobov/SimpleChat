package query

import (
	"context"
	"errors"
	"slices"
	"strconv"
	"time"

	"github.com/jackc/pgx/v5"
)

type messageAccess struct {
	membership string
	last       int64
	role       string
	group      bool
	blocked    bool
	floor      int64
}

// A block disables edits, but does not hide existing history. The membership
// and (for event pages) journal floor must belong to the same snapshot.
func authorizeRead(ctx context.Context, tx pgx.Tx, actor, chat string, events bool) (messageAccess, error) {
	var a messageAccess
	err := tx.QueryRow(ctx, `
        SELECT m.id::text, c.last_event_seq, m.role, c.kind = 'group',
               EXISTS (
                  SELECT FROM user_blocks b
                  WHERE (b.blocker_id = d.first_account_id AND b.blocked_id = d.second_account_id)
                     OR (b.blocker_id = d.second_account_id AND b.blocked_id = d.first_account_id)
               ),
               CASE WHEN $3::boolean THEN
                   COALESCE((SELECT floor FROM chat_event_floors WHERE chat_id = c.id), 0)
                   ELSE 0 END
        FROM memberships m
        JOIN chats c ON c.id = m.chat_id
        LEFT JOIN direct_chats d ON d.chat_id = c.id
        WHERE m.account_id = $1 AND m.chat_id = $2 AND c.closed_at IS NULL
          AND (c.saved_owner_id IS NULL OR c.saved_owner_id = $1)
    `, actor, chat, events).Scan(&a.membership, &a.last, &a.role, &a.group, &a.blocked, &a.floor)
	if errors.Is(err, pgx.ErrNoRows) {
		return a, Fail(404, "chat_not_found")
	}
	return a, err
}

type messageRow struct {
	id, sender, clientID                       string
	kind, text                                 string
	mentions                                   []mention
	createdSeq, updatedSeq                     int64
	version                                    int
	createdAt                                  time.Time
	editedAt, deletedAt                        *time.Time
	assetID, stickerID, replyID, forwardAuthor string
}

const messageSelect = `
    SELECT id::text, sender_id::text, client_message_id::text, kind, text, mentions,
           created_seq, updated_seq, content_version, created_at, edited_at, deleted_at,
           COALESCE(asset_id::text, ''), COALESCE(sticker_id, ''),
           COALESCE(reply_to_message_id::text, ''), COALESCE(forward_author, '')
    FROM messages WHERE chat_id = $1 `

func scanMessage(row pgx.CollectableRow) (messageRow, error) {
	var m messageRow
	err := row.Scan(&m.id, &m.sender, &m.clientID, &m.kind, &m.text, &m.mentions,
		&m.createdSeq, &m.updatedSeq, &m.version, &m.createdAt, &m.editedAt, &m.deletedAt,
		&m.assetID, &m.stickerID, &m.replyID, &m.forwardAuthor)
	return m, err
}

func readMessages(ctx context.Context, tx pgx.Tx, sql string, args ...any) ([]messageRow, error) {
	rows, err := tx.Query(ctx, sql, args...)
	if err != nil {
		return nil, err
	}
	return pgx.CollectRows(rows, scanMessage)
}

func messagesByID(ctx context.Context, tx pgx.Tx, chat string, ids []string) ([]messageRow, error) {
	if len(ids) == 0 {
		return nil, nil
	}
	return readMessages(ctx, tx, messageSelect+`AND id = ANY($2::text[]::uuid[])`, chat, ids)
}

// Fetch one extra row before reversing. Gaps in created_seq are expected,
// because edits and membership changes also consume sequence numbers.
func preceding(ctx context.Context, tx pgx.Tx, chat string, before int64, limit int) ([]messageRow, bool, error) {
	var page []messageRow
	var err error
	if before == 0 {
		page, err = readMessages(ctx, tx, messageSelect+`ORDER BY created_seq DESC LIMIT $2`, chat, limit+1)
	} else {
		page, err = readMessages(ctx, tx, messageSelect+`AND created_seq < $2 ORDER BY created_seq DESC LIMIT $3`, chat, before, limit+1)
	}
	if err != nil {
		return nil, false, err
	}
	more := len(page) > limit
	if more {
		page = page[:limit]
	}
	slices.Reverse(page)
	return page, more, nil
}

func History(ctx context.Context, tx pgx.Tx, actor, chat string, before int64, limit int) (any, error) {
	access, err := authorizeRead(ctx, tx, actor, chat, false)
	if err != nil {
		return nil, err
	}
	page, more, err := preceding(ctx, tx, chat, before, limit)
	if err != nil {
		return nil, err
	}
	items, err := messageViews(ctx, tx, actor, chat, access, page)
	if err != nil {
		return nil, err
	}
	return Record{
		"membership_id": access.membership, "snapshot_seq": strconv.FormatInt(access.last, 10),
		"items": items, "has_more": more,
	}, nil
}

func Context(ctx context.Context, tx pgx.Tx, actor, chat, message string) (any, error) {
	const radius = 20
	access, err := authorizeRead(ctx, tx, actor, chat, false)
	if err != nil {
		return nil, err
	}
	center, err := readMessages(ctx, tx, messageSelect+`AND id = $2`, chat, message)
	if err != nil {
		return nil, err
	}
	if len(center) == 0 {
		return nil, Fail(404, "message_not_found")
	}
	seq := center[0].createdSeq
	page, hasBefore, err := preceding(ctx, tx, chat, seq, radius)
	if err != nil {
		return nil, err
	}
	after, err := readMessages(ctx, tx, messageSelect+`AND created_seq > $2 ORDER BY created_seq LIMIT $3`, chat, seq, radius+1)
	if err != nil {
		return nil, err
	}
	page = append(page, center[0])
	page = append(page, after[:min(len(after), radius)]...)
	items, err := messageViews(ctx, tx, actor, chat, access, page)
	if err != nil {
		return nil, err
	}
	return Record{
		"membership_id": access.membership, "snapshot_seq": strconv.FormatInt(access.last, 10),
		"items": items, "has_before": hasBefore, "has_after": len(after) > radius,
	}, nil
}

// CurrentAccess supplies the same visibility and moderation flags to the
// writer. A write must already hold the conversation lock.
func CurrentAccess(ctx context.Context, tx pgx.Tx, actor, chat string) (string, string, bool, bool, error) {
	a, err := authorizeRead(ctx, tx, actor, chat, false)
	return a.membership, a.role, a.group, a.blocked, err
}

// MessageWithAccess serializes one mutation result before its transaction
// commits. The caller has already checked membership under the chat lock.
func MessageWithAccess(ctx context.Context, tx pgx.Tx, actor, chat, message, role string, group, blocked bool) (any, error) {
	access := messageAccess{role: role, group: group, blocked: blocked}
	rows, err := readMessages(ctx, tx, messageSelect+"AND id=$2", chat, message)
	if err != nil {
		return nil, err
	}
	if len(rows) != 1 {
		return nil, Fail(404, "message_not_found")
	}
	views, err := messageViews(ctx, tx, actor, chat, access, rows)
	if err != nil {
		return nil, err
	}
	return views[0], nil
}

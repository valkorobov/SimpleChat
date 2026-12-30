package query

import (
	"context"

	"github.com/jackc/pgx/v5"
)

type forwardOrigin struct {
	CopyID       string  `json:"copy_id"`
	GroupTitle   string  `json:"group_title"`
	ChatID       string  `json:"chat_id"`
	MembershipID string  `json:"membership_id"`
	MessageID    *string `json:"message_id,omitempty"`
}

func Origins(ctx context.Context, tx pgx.Tx, actor, chat, membership string, ids []string) (any, error) {
	access, err := authorizeRead(ctx, tx, actor, chat, false)
	if err != nil {
		return nil, err
	}
	if access.membership != membership {
		return nil, Fail(409, "stale_membership")
	}

	// Only current members of the source group can see its title at forwarding
	// time. Deleting the original removes the link, but keeps that title.
	rows, err := tx.Query(ctx, `
        SELECT m.id::text, m.origin_title, c.id::text, a.id::text, original.id::text
        FROM messages m
        JOIN chats c ON c.id = m.origin_chat
        JOIN memberships a ON a.chat_id = c.id
        LEFT JOIN messages original ON original.id = m.origin_message
            AND original.chat_id = c.id AND original.deleted_at IS NULL
        WHERE m.id = ANY($3::text[]::uuid[]) AND m.chat_id = $2 AND m.deleted_at IS NULL
          AND a.account_id = $1 AND c.closed_at IS NULL AND c.kind = 'group'
    `, actor, chat, ids)
	if err != nil {
		return nil, err
	}
	return pgx.CollectRows(rows, func(row pgx.CollectableRow) (forwardOrigin, error) {
		var o forwardOrigin
		err := row.Scan(&o.CopyID, &o.GroupTitle, &o.ChatID, &o.MembershipID, &o.MessageID)
		return o, err
	})
}

package query

import (
	"context"
	"errors"

	"github.com/jackc/pgx/v5"
)

// Readers is the audience of a chat.changed hint. Visibility of the dialogue
// in Inbox and blocks between members do not revoke access to the journal.
func Readers(ctx context.Context, tx pgx.Tx, chat string) ([]string, error) {
	rows, err := tx.Query(ctx, `
		SELECT m.account_id
		FROM memberships m JOIN chats c ON c.id = m.chat_id
		WHERE m.chat_id = $1 AND c.closed_at IS NULL
		  AND (c.saved_owner_id IS NULL OR c.saved_owner_id = m.account_id)`, chat)
	if err != nil {
		return nil, err
	}
	return pgx.CollectRows(rows, pgx.RowTo[string])
}

// Keep in sync with Chat's _visible_peers. Opening a profile or sharing a
// group does not grant visibility. Recheck both directions of every block.
const visiblePeers = `
WITH pairs AS (
    SELECT c.id AS chat_id, m.id AS membership_id, d.first_account_id, d.second_account_id,
           CASE WHEN d.first_account_id = $1 THEN d.second_account_id
                ELSE d.first_account_id END AS peer_id
    FROM memberships m
    JOIN chats c ON c.id = m.chat_id
    JOIN direct_chats d ON d.chat_id = m.chat_id
    WHERE m.account_id = $1 AND c.closed_at IS NULL AND c.last_event_seq > 0
), visible AS (
    SELECT * FROM pairs
    WHERE NOT EXISTS (SELECT FROM user_blocks WHERE blocker_id = $1 AND blocked_id = peer_id)
      AND NOT EXISTS (SELECT FROM user_blocks WHERE blocker_id = peer_id AND blocked_id = $1)
)
`

func PresencePeers(ctx context.Context, tx pgx.Tx, actor string) (map[string]string, error) {
	rows, err := tx.Query(ctx, visiblePeers+"SELECT chat_id, peer_id FROM visible", actor)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	peers := make(map[string]string)
	for rows.Next() {
		var chat, peer string
		if err := rows.Scan(&chat, &peer); err != nil {
			return nil, err
		}
		peers[chat] = peer
	}
	return peers, rows.Err()
}

// TypingPeer also binds the author to this exact membership and requires
// the other member of the direct pair to still belong to the chat.
func TypingPeer(ctx context.Context, tx pgx.Tx, actor, chat, membership string) (*string, error) {
	var peer string
	err := tx.QueryRow(ctx, visiblePeers+`
		SELECT peer_id FROM visible v
		WHERE v.chat_id = $2 AND v.membership_id = $3
		  AND $1 IN (v.first_account_id, v.second_account_id)
		  AND EXISTS (SELECT FROM memberships m
		              WHERE m.chat_id = v.chat_id AND m.account_id = v.peer_id AND m.account_id <> $1)`,
		actor, chat, membership).Scan(&peer)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, nil
	}
	return &peer, err
}

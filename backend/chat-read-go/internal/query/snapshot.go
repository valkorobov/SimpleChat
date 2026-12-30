package query

import (
	"context"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgtype"
)

// Resolve visibility from the live membership, never from the version hints.
// The sender's multirange, block flags, profiles and avatars can change
// independently of the event watermark and must be fresh even on cache hits.
const snapshotEntries = `
WITH visible AS (
    SELECT c.id AS chat_id, m.id AS membership_id, c.created_at, c.last_event_seq,
           m.last_read_seq, c.title, c.description, m.role, m.pinned_at,
           m.archived, m.hidden, m.muted, c.kind = 'saved' AS saved,
           CASE WHEN d.first_account_id = $1 THEN d.second_account_id
                ELSE d.first_account_id END AS peer_id
    FROM memberships m
    JOIN chats c ON c.id = m.chat_id
    LEFT JOIN direct_chats d ON d.chat_id = m.chat_id
    WHERE m.account_id = $1 AND c.closed_at IS NULL
      AND (c.saved_owner_id IS NULL OR c.saved_owner_id = $1)
      AND (m.opened_at IS NOT NULL OR c.last_event_seq > 0)
)
SELECT v.chat_id, v.membership_id, v.peer_id, v.created_at, v.last_event_seq,
       v.last_read_seq, v.title, v.description,
       (SELECT count(*) FROM memberships WHERE chat_id = v.chat_id),
       v.role, v.pinned_at, v.archived, v.hidden, v.muted,
       EXISTS (SELECT FROM user_blocks WHERE blocker_id = $1 AND blocked_id = v.peer_id),
       EXISTS (SELECT FROM user_blocks WHERE blocker_id = v.peer_id AND blocked_id = $1),
       r.spans, v.saved, p.username, p.display_name, coalesce(pa.id, ga.id)
FROM visible v
LEFT JOIN read_receipts r ON r.chat_id = v.chat_id AND r.sender_id = $1
LEFT JOIN chat_profiles p ON p.account_id = v.peer_id
LEFT JOIN media_assets pa ON pa.chat_id IS NULL AND pa.owner_id = v.peer_id
    AND pa.kind = 'avatar' AND pa.status = 'attached'
LEFT JOIN media_assets ga ON ga.chat_id = v.chat_id AND v.peer_id IS NULL AND NOT v.saved
    AND ga.kind = 'avatar' AND ga.status = 'attached'`

const ownAvatar = `
SELECT (SELECT id FROM media_assets
        WHERE owner_id = $1 AND chat_id IS NULL AND kind = 'avatar' AND status = 'attached')`

type snapshotSpan struct {
	AfterSeq   int64 `json:"after_seq"`
	ThroughSeq int64 `json:"through_seq"`
}

// The exported fields are the v1 ChatItem. v2 also needs the original
// nullable title and the two separate block flags.
type snapshotItem struct {
	ChatID       string          `json:"chat_id"`
	MembershipID string          `json:"membership_id"`
	Peer         *peer           `json:"peer"`
	CreatedAt    string          `json:"created_at"`
	LastEventSeq int64           `json:"last_event_seq"`
	LastReadSeq  int64           `json:"last_read_seq"`
	LastMessage  *previewMessage `json:"last_message"`
	UnreadCount  int64           `json:"unread_count"`
	Title        string          `json:"title"`
	Description  *string         `json:"description"`
	MembersCount int             `json:"members_count"`
	Role         string          `json:"role"`
	PinnedAt     *string         `json:"pinned_at"`
	Archived     bool            `json:"archived"`
	Hidden       bool            `json:"hidden"`
	Muted        bool            `json:"muted"`
	BlockedByMe  bool            `json:"blocked_by_me"`
	Blocked      bool            `json:"blocked"`
	AvatarID     *string         `json:"avatar_id"`
	ReadReceipts []snapshotSpan  `json:"read_receipts"`
	Saved        bool            `json:"saved"`

	id            pgtype.UUID
	rawTitle      *string
	blockedByPeer bool
	reuseCount    bool
	reusePreview  bool
}

func scanSnapshotItem(row pgx.CollectableRow) (snapshotItem, error) {
	var item snapshotItem
	var created time.Time
	var pinned *time.Time
	var peerID, username, displayName *string
	var spans pgtype.Multirange[pgtype.Range[int64]]
	err := row.Scan(
		&item.id, &item.MembershipID, &peerID, &created, &item.LastEventSeq,
		&item.LastReadSeq, &item.rawTitle, &item.Description, &item.MembersCount,
		&item.Role, &pinned, &item.Archived, &item.Hidden, &item.Muted,
		&item.BlockedByMe, &item.blockedByPeer, &spans, &item.Saved, &username,
		&displayName, &item.AvatarID,
	)
	if err != nil {
		return snapshotItem{}, err
	}
	item.ChatID = item.id.String()
	item.CreatedAt = Time(created)
	item.PinnedAt = snapshotTime(pinned)
	item.Blocked = item.BlockedByMe || item.blockedByPeer
	item.ReadReceipts = make([]snapshotSpan, 0, len(spans))
	for _, span := range spans {
		if span.Valid && span.LowerType != pgtype.Unbounded && span.UpperType != pgtype.Unbounded &&
			span.LowerType != pgtype.Empty {
			item.ReadReceipts = append(item.ReadReceipts, snapshotSpan{span.Lower, span.Upper})
		}
	}
	switch {
	case item.Saved:
		item.Title = "Избранное"
	case peerID != nil:
		if username == nil || displayName == nil {
			// A partial list would look like revoked access to Inbox.
			return snapshotItem{}, Fail(503, "profile_unavailable")
		}
		item.Peer = &peer{AccountID: *peerID, Username: *username, DisplayName: *displayName}
		item.Title = *displayName
	case item.rawTitle != nil:
		item.Title = *item.rawTitle
	}
	return item, nil
}

func snapshotTime(t *time.Time) *string {
	if t == nil {
		return nil
	}
	stamp := Time(*t)
	return &stamp
}

func (item *snapshotItem) checkReuse(known map[string]Version, previews map[string]bool, v2 bool) {
	version, ok := known[item.MembershipID]
	item.reuseCount = ok && version == (Version{ChatID: item.ChatID, LastEventSeq: item.LastEventSeq, LastReadSeq: item.LastReadSeq})
	// Group previews must resolve the author from the current directory.
	item.reusePreview = v2 && item.reuseCount && (item.Peer != nil || item.Saved) && previews[item.MembershipID]
}

// Preserve SnapshotEntry and SnapshotRow column order. Null count authorizes
// reuse. A null message means an empty chat, distinct from the "reuse" marker.
func (item *snapshotItem) compact() [5]any {
	var peerID *string
	if item.Peer != nil {
		peerID = &item.Peer.AccountID
	}
	entry := [18]any{
		item.ChatID, item.MembershipID, peerID, item.CreatedAt, item.LastEventSeq,
		item.LastReadSeq, item.rawTitle, item.Description, item.MembersCount,
		item.Role, item.PinnedAt, item.Archived, item.Hidden, item.Muted,
		item.BlockedByMe, item.blockedByPeer, item.ReadReceipts, item.Saved,
	}
	var count any = item.UnreadCount
	if item.reuseCount {
		count = nil
	}
	var message any = item.LastMessage
	if item.reusePreview {
		message = "reuse"
	}
	return [5]any{entry, item.Peer, item.AvatarID, count, message}
}

// Snapshot reads both versions of the private Inbox protocol inside the
// caller's read-only, repeatable-read transaction. Inbox sorts the result.
func Snapshot(ctx context.Context, tx pgx.Tx, account string, known map[string]Version, previews map[string]bool, v2 bool) (any, error) {
	rows, err := tx.Query(ctx, snapshotEntries, account)
	if err != nil {
		return nil, err
	}
	items, err := pgx.CollectRows(rows, scanSnapshotItem)
	if err != nil {
		return nil, err
	}

	var avatar *string
	if err := tx.QueryRow(ctx, ownAvatar, account).Scan(&avatar); err != nil {
		return nil, err
	}
	for i := range items {
		items[i].checkReuse(known, previews, v2)
	}
	if err := loadPreviews(ctx, tx, account, items); err != nil {
		return nil, err
	}

	result := Record{"account_id": account, "total": len(items), "own_avatar_id": avatar}
	if v2 {
		compact := make([][5]any, len(items))
		for i := range items {
			compact[i] = items[i].compact()
		}
		result["version"] = 2
		result["items"] = compact
	} else {
		reuse := make([]string, 0)
		for i := range items {
			if items[i].reuseCount {
				reuse = append(reuse, items[i].MembershipID)
			}
		}
		result["reuse"] = reuse
		result["items"] = items
	}
	return result, nil
}

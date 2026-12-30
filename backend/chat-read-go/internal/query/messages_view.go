package query

import (
	"context"

	"github.com/jackc/pgx/v5"
)

type mention struct {
	AccountID string `json:"account_id"`
	Start     int    `json:"start"`
	End       int    `json:"end"`
}

type reaction struct {
	Emoji string `json:"emoji_id"`
	Count int    `json:"count"`
	Mine  bool   `json:"mine"`
}

type attachment struct {
	ID         string   `json:"asset_id"`
	Name       string   `json:"name"`
	MIME       string   `json:"mime"`
	Size       int64    `json:"size"`
	HasPreview bool     `json:"has_preview"`
	Width      *int     `json:"width,omitempty"`
	Height     *int     `json:"height,omitempty"`
	Duration   *float64 `json:"duration,omitempty"`
	Voice      bool     `json:"voice,omitempty"`
	Waveform   []int    `json:"waveform,omitzero"`
}

type replyPreview struct {
	ID         string  `json:"message_id"`
	CreatedSeq int64   `json:"created_seq,string"`
	UpdatedSeq int64   `json:"updated_seq,string"`
	DeletedAt  string  `json:"deleted_at,omitempty"`
	Sender     string  `json:"sender_id,omitempty"`
	Kind       string  `json:"kind,omitempty"`
	Text       *string `json:"text,omitempty"`
	Author     *peer   `json:"author,omitempty"`
}

// Only the author's display name accompanies a forward. Group metadata
// requires a separate Origins lookup with current access to both chats.
type messageView struct {
	ID            string        `json:"message_id"`
	ChatID        string        `json:"chat_id"`
	Sender        string        `json:"sender_id"`
	ClientID      string        `json:"client_message_id,omitempty"`
	Kind          string        `json:"kind"`
	Text          string        `json:"text"`
	CreatedSeq    int64         `json:"created_seq,string"`
	UpdatedSeq    int64         `json:"updated_seq,string"`
	Version       int           `json:"content_version"`
	CreatedAt     string        `json:"created_at"`
	EditedAt      string        `json:"edited_at,omitempty"`
	DeletedAt     string        `json:"deleted_at,omitempty"`
	Mentions      []mention     `json:"mentions"`
	Reactions     []reaction    `json:"reactions"`
	Author        *peer         `json:"author,omitempty"`
	Attachment    *attachment   `json:"attachment,omitempty"`
	Caption       string        `json:"caption,omitempty"`
	StickerID     string        `json:"sticker_id,omitempty"`
	Reply         *replyPreview `json:"reply_to,omitempty"`
	ForwardedFrom Record        `json:"forwarded_from,omitempty"`
	CanEdit       bool          `json:"can_edit"`
	CanDelete     bool          `json:"can_delete"`
}

func readKind(kind string) string {
	if kind == "voice" {
		return "file"
	}
	return kind
}

func (m *messageRow) preview(author *peer) *replyPreview {
	r := &replyPreview{ID: m.id, CreatedSeq: m.createdSeq, UpdatedSeq: m.updatedSeq}
	if m.deletedAt != nil {
		r.DeletedAt = Time(*m.deletedAt)
		return r
	}
	text := m.text
	if m.kind == "voice" {
		text = "Голосовое сообщение"
	} else {
		// Count code points, not bytes or UTF-16 units.
		n := 0
		for offset := range text {
			if n == 160 {
				text = text[:offset]
				break
			}
			n++
		}
	}
	r.Text, r.Kind, r.Sender, r.Author = &text, readKind(m.kind), m.sender, author
	return r
}

type messageExtras struct {
	authors   map[string]*peer
	roles     map[string]string
	replies   map[string]*messageRow
	reactions map[string][]reaction
	files     map[string]*attachment
}

func (m *messageRow) view(actor, chat string, access messageAccess, extra messageExtras) messageView {
	v := messageView{
		ID: m.id, ChatID: chat, Sender: m.sender, Kind: readKind(m.kind), Text: m.text,
		CreatedSeq: m.createdSeq, UpdatedSeq: m.updatedSeq, Version: m.version, CreatedAt: Time(m.createdAt),
		Mentions: m.mentions, Reactions: []reaction{},
	}
	if actor == m.sender {
		v.ClientID = m.clientID
	}
	if m.editedAt != nil {
		v.EditedAt = Time(*m.editedAt)
	}
	if m.deletedAt != nil {
		v.DeletedAt = Time(*m.deletedAt)
		return v
	}

	v.Author = extra.authors[m.sender]
	v.StickerID = m.stickerID
	if list := extra.reactions[m.id]; len(list) > 0 {
		v.Reactions = list
	}
	if a := extra.files[m.assetID]; a != nil {
		v.Attachment, v.Caption = a, m.text
	}
	if target := extra.replies[m.replyID]; target != nil {
		v.Reply = target.preview(extra.authors[target.sender])
	}
	if m.forwardAuthor != "" {
		v.ForwardedFrom = Record{"author_display_name": m.forwardAuthor}
	}
	v.CanEdit = actor == m.sender && !access.blocked && m.forwardAuthor == "" && m.kind != "voice" && m.kind != "sticker"
	// A departed sender has the same moderation rules as an ordinary member.
	role, present := extra.roles[m.sender]
	v.CanDelete = actor == m.sender || access.group && (access.role == "owner" ||
		access.role == "admin" && (!present || role == "member"))
	return v
}

func messageViews(ctx context.Context, tx pgx.Tx, actor, chat string, access messageAccess, page []messageRow) ([]messageView, error) {
	var extra messageExtras
	var changed, files []string
	var hasReplies bool
	for i := range page {
		m := &page[i]
		if m.deletedAt != nil {
			continue
		}
		if m.updatedSeq > m.createdSeq {
			changed = append(changed, m.id)
		}
		if m.assetID != "" {
			files = append(files, m.assetID)
		}
		hasReplies = hasReplies || m.replyID != ""
	}

	if hasReplies {
		if err := extra.loadReplies(ctx, tx, chat, page); err != nil {
			return nil, err
		}
	}
	if access.group && len(page) > 0 {
		if err := extra.loadAuthors(ctx, tx, chat, page, access.role == "admin"); err != nil {
			return nil, err
		}
	}
	if len(changed) > 0 {
		if err := extra.loadReactions(ctx, tx, actor, changed); err != nil {
			return nil, err
		}
	}
	if len(files) > 0 {
		if err := extra.loadFiles(ctx, tx, files); err != nil {
			return nil, err
		}
	}

	views := make([]messageView, len(page))
	for i := range page {
		views[i] = page[i].view(actor, chat, access, extra)
	}
	return views, nil
}

// Resolve at most one level, reusing page rows. Extra targets are always
// scoped to this chat and must not enter the page or trigger asset lookups.
func (x *messageExtras) loadReplies(ctx context.Context, tx pgx.Tx, chat string, page []messageRow) error {
	x.replies = make(map[string]*messageRow, len(page))
	for i := range page {
		x.replies[page[i].id] = &page[i]
	}
	var missing []string
	for i := range page {
		m := &page[i]
		if _, found := x.replies[m.replyID]; !found && m.replyID != "" && m.deletedAt == nil {
			missing = append(missing, m.replyID)
			x.replies[m.replyID] = nil
		}
	}
	targets, err := messagesByID(ctx, tx, chat, missing)
	if err != nil {
		return err
	}
	for i := range targets {
		x.replies[targets[i].id] = &targets[i]
	}
	return nil
}

func (x *messageExtras) loadAuthors(ctx context.Context, tx pgx.Tx, chat string, page []messageRow, admin bool) error {
	x.authors = make(map[string]*peer)
	var ids []string
	include := func(m *messageRow) {
		if m != nil && m.deletedAt == nil {
			if _, found := x.authors[m.sender]; !found {
				x.authors[m.sender] = nil
				ids = append(ids, m.sender)
			}
		}
	}
	for i := range page {
		include(&page[i])
		include(x.replies[page[i].replyID])
	}
	if len(ids) == 0 {
		return nil
	}
	// A role is authoritative even when the profile projection is missing.
	rows, err := tx.Query(ctx, `
        SELECT a.id::text, p.username, p.display_name, m.role
        FROM unnest($1::text[]::uuid[]) a(id)
        LEFT JOIN chat_profiles p ON p.account_id = a.id
        LEFT JOIN memberships m ON $3::boolean AND m.chat_id = $2 AND m.account_id = a.id
    `, ids, chat, admin)
	if err != nil {
		return err
	}
	defer rows.Close()
	if admin {
		x.roles = make(map[string]string, len(ids))
	}
	for rows.Next() {
		var id string
		var username, name, role *string
		if err := rows.Scan(&id, &username, &name, &role); err != nil {
			return err
		}
		if username != nil && name != nil {
			x.authors[id] = &peer{AccountID: id, Username: *username, DisplayName: *name}
		}
		if role != nil {
			x.roles[id] = *role
		}
	}
	return rows.Err()
}

func (x *messageExtras) loadReactions(ctx context.Context, tx pgx.Tx, actor string, ids []string) error {
	rows, err := tx.Query(ctx, `
        SELECT message_id::text, emoji_id, count(*), bool_or(account_id = $1)
        FROM message_reactions WHERE message_id = ANY($2::text[]::uuid[])
        GROUP BY message_id, emoji_id ORDER BY emoji_id
    `, actor, ids)
	if err != nil {
		return err
	}
	defer rows.Close()
	x.reactions = make(map[string][]reaction)
	for rows.Next() {
		var id string
		var r reaction
		if err := rows.Scan(&id, &r.Emoji, &r.Count, &r.Mine); err != nil {
			return err
		}
		x.reactions[id] = append(x.reactions[id], r)
	}
	return rows.Err()
}

func (x *messageExtras) loadFiles(ctx context.Context, tx pgx.Tx, ids []string) error {
	rows, err := tx.Query(ctx, `
        SELECT id::text, name, COALESCE(NULLIF(content_type, ''), mime),
               COALESCE(NULLIF(content_size, 0), size), has_preview, width, height,
               duration, kind = 'voice', CASE WHEN kind = 'voice' THEN waveform END
        FROM media_assets WHERE id = ANY($1::text[]::uuid[]) AND status = 'attached'
    `, ids)
	if err != nil {
		return err
	}
	defer rows.Close()
	x.files = make(map[string]*attachment, len(ids))
	for rows.Next() {
		var a attachment
		if err := rows.Scan(&a.ID, &a.Name, &a.MIME, &a.Size, &a.HasPreview,
			&a.Width, &a.Height, &a.Duration, &a.Voice, &a.Waveform); err != nil {
			return err
		}
		x.files[a.ID] = &a
	}
	return rows.Err()
}

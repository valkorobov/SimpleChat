package snapshot

import (
	"bytes"
	"encoding/json"

	"github.com/google/uuid"
)

// These fields may explicitly be null. An absent field indicates a partial
// snapshot and must trigger a full read instead of silently clearing a card.
type nullable[T any] struct {
	set   bool
	value *T
}

func (n *nullable[T]) UnmarshalJSON(data []byte) error {
	n.set = true
	if bytes.Equal(data, []byte("null")) {
		n.value = nil
		return nil
	}
	return json.Unmarshal(data, &n.value)
}

// row is the private v1 representation, including numeric sequence numbers.
// Required zero-valued positions and flags use pointers to distinguish absence.
type row struct {
	Chat        uuid.UUID           `json:"chat_id"`
	Membership  uuid.UUID           `json:"membership_id"`
	Peer        nullable[peer]      `json:"peer"`
	Created     timestamp           `json:"created_at"`
	Event       *int64              `json:"last_event_seq"`
	Read        *int64              `json:"last_read_seq"`
	Message     nullable[message]   `json:"last_message"`
	Unread      *int64              `json:"unread_count"`
	Title       *string             `json:"title"`
	Description nullable[string]    `json:"description"`
	Members     *int                `json:"members_count"`
	Role        string              `json:"role"`
	Pinned      nullable[timestamp] `json:"pinned_at"`
	Archived    *bool               `json:"archived"`
	Hidden      *bool               `json:"hidden"`
	Muted       *bool               `json:"muted"`
	BlockedByMe *bool               `json:"blocked_by_me"`
	Blocked     *bool               `json:"blocked"`
	Avatar      *uuid.UUID          `json:"avatar_id"`
	Receipts    []receipt           `json:"read_receipts"`
	Saved       bool                `json:"saved"`

	reuseMessage bool
}

func (r *row) complete() bool {
	return r.Chat != uuid.Nil && r.Membership != uuid.Nil &&
		r.Peer.set && !r.Created.IsZero() && r.Event != nil && r.Read != nil &&
		r.Message.set && r.Title != nil && r.Description.set && r.Members != nil &&
		(r.Role == "owner" || r.Role == "admin" || r.Role == "member") &&
		r.Pinned.set && r.Archived != nil && r.Hidden != nil && r.Muted != nil &&
		r.BlockedByMe != nil && r.Blocked != nil
}

// compact decodes SnapshotRow and SnapshotEntry in the v2 column order.
type compact row

func tuple(raw []byte, columns ...any) error {
	// Unmarshal directly into the provided pointers. A Go array would silently
	// truncate unexpected trailing columns, so check the decoded slice length.
	n := len(columns)
	if json.Unmarshal(raw, &columns) != nil || len(columns) != n {
		return invalid
	}
	return nil
}

func (r *compact) UnmarshalJSON(raw []byte) error {
	var entry, tail json.RawMessage
	if tuple(raw, &entry, &r.Peer.value, &r.Avatar, &r.Unread, &tail) != nil {
		return invalid
	}
	var peerID *uuid.UUID
	var blockedByPeer, saved *bool
	if tuple(entry, &r.Chat, &r.Membership, &peerID, &r.Created, &r.Event, &r.Read, &r.Title,
		&r.Description.value, &r.Members, &r.Role, &r.Pinned.value,
		&r.Archived, &r.Hidden, &r.Muted, &r.BlockedByMe, &blockedByPeer, &r.Receipts, &saved) != nil ||
		(r.Peer.value == nil) != (peerID == nil) || (peerID != nil && *peerID != r.Peer.value.Account) ||
		r.BlockedByMe == nil || blockedByPeer == nil || r.Receipts == nil || saved == nil {
		return invalid
	}
	r.Saved = *saved
	blocked := *r.BlockedByMe || *blockedByPeer
	r.Blocked = &blocked
	r.Peer.set, r.Description.set, r.Pinned.set = true, true, true
	switch {
	case r.Saved:
		title := "Избранное"
		r.Title = &title
	case r.Peer.value != nil:
		r.Title = r.Peer.value.Display
	case r.Title == nil:
		r.Title = new(string)
	}
	switch {
	case tail == nil:
		// JSON null clears a tuple slot without calling its UnmarshalJSON.
		r.Message.set = true
	case bytes.Equal(tail, []byte(`"reuse"`)):
		r.reuseMessage, r.Message.set = true, true
	case r.Message.UnmarshalJSON(tail) != nil:
		return invalid
	}
	return nil
}

func (r *row) card(count Count) card {
	kind := "group"
	if r.Saved {
		kind = "saved"
	} else if r.Peer.value != nil {
		kind = "direct"
	}
	if r.Receipts == nil {
		r.Receipts = []receipt{}
	}
	return card{
		Kind: kind, Chat: r.Chat, Membership: r.Membership,
		Peer: r.Peer.value, Title: *r.Title, Description: r.Description.value,
		Members: *r.Members, Role: r.Role, Pinned: r.Pinned.value,
		Archived: *r.Archived, Hidden: *r.Hidden, Muted: *r.Muted,
		BlockedByMe: *r.BlockedByMe, Blocked: *r.Blocked, Avatar: r.Avatar,
		Created: r.Created, Event: count.Event, Read: count.Read,
		Receipts: r.Receipts, Message: r.Message.value, Unread: count.Unread,
	}
}

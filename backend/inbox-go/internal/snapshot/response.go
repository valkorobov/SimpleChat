package snapshot

import (
	"encoding/json"
	"errors"
	"strconv"
	"time"

	"github.com/google/uuid"
)

// PostgreSQL timestamps are precise to microseconds. The public API emits
// all six fractional digits, or no fraction at all for whole seconds.
type timestamp struct{ time.Time }

func (t timestamp) MarshalJSON() ([]byte, error) {
	const whole = `"2006-01-02T15:04:05Z07:00"`
	const micros = `"2006-01-02T15:04:05.000000Z07:00"`
	pattern := micros
	if t.Nanosecond() < 1000 {
		pattern = whole
	}
	return t.AppendFormat(make([]byte, 0, 34), pattern), nil
}

// Chat sends 64-bit JSON numbers. The client expects decimal strings.
type sequence int64

func (s sequence) MarshalJSON() ([]byte, error) {
	return append(strconv.AppendInt([]byte{'"'}, int64(s), 10), '"'), nil
}

type peer struct {
	Account  uuid.UUID `json:"account_id"`
	Username *string   `json:"username"`
	Display  *string   `json:"display_name"`
}

func (p *peer) valid() bool {
	return p.Account != uuid.Nil && p.Username != nil && p.Display != nil
}

type message struct {
	ID       uuid.UUID  `json:"message_id"`
	Sender   uuid.UUID  `json:"sender_id"`
	Text     *string    `json:"text"`
	Created  timestamp  `json:"created_at"`
	Sequence sequence   `json:"created_seq"`
	Author   *peer      `json:"author"`
	Deleted  *timestamp `json:"deleted_at"`
}

type receipt struct {
	After   *sequence `json:"after_seq"`
	Through sequence  `json:"through_seq"`
}

type card struct {
	Kind        string     `json:"kind"`
	Chat        uuid.UUID  `json:"chat_id"`
	Membership  uuid.UUID  `json:"membership_id"`
	Peer        *peer      `json:"peer"`
	Title       string     `json:"title"`
	Description *string    `json:"description"`
	Members     int        `json:"members_count"`
	Role        string     `json:"role"`
	Pinned      *timestamp `json:"pinned_at"`
	Archived    bool       `json:"archived"`
	Hidden      bool       `json:"hidden"`
	Muted       bool       `json:"muted"`
	BlockedByMe bool       `json:"blocked_by_me"`
	Blocked     bool       `json:"blocked"`
	Avatar      *uuid.UUID `json:"avatar_id"`
	Created     timestamp  `json:"created_at"`
	Event       int64      `json:"last_event_seq,string"`
	Read        int64      `json:"last_read_seq,string"`
	Receipts    []receipt  `json:"read_receipts"`
	Message     *message   `json:"last_message"`
	Unread      int64      `json:"unread_count"`
}

func (c *card) stamp() time.Time {
	if c.Pinned != nil {
		return c.Pinned.Time
	}
	if c.Message != nil {
		return c.Message.Created.Time
	}
	return c.Created.Time
}

func (c *card) valid(account uuid.UUID, v2 bool) bool {
	if c.Peer != nil && !c.Peer.valid() {
		return false
	}
	if c.Kind == "saved" && (c.Peer != nil || len(c.Receipts) != 0 || c.Unread != 0) {
		return false
	}
	for _, span := range c.Receipts {
		if span.After == nil || *span.After < 0 || *span.After >= span.Through || int64(span.Through) > c.Event {
			return false
		}
	}
	m := c.Message
	if m == nil {
		// A group may have membership events before its first message.
		return (c.Kind == "group" || c.Event == 0) && (!v2 || c.Unread == 0)
	}
	if m.ID == uuid.Nil || m.Sender == uuid.Nil || m.Text == nil ||
		m.Created.IsZero() || m.Sequence <= 0 || int64(m.Sequence) > c.Event ||
		(m.Deleted != nil && *m.Text != "") {
		return false
	}
	if m.Author != nil && (c.Kind != "group" || !m.Author.valid() || m.Author.Account != m.Sender) {
		return false
	}
	return c.Kind == "group" || m.Sender == account || (c.Peer != nil && m.Sender == c.Peer.Account)
}

type securityEvent struct {
	ID      *int64    `json:"id"`
	Kind    string    `json:"kind"`
	Created timestamp `json:"created_at"`
	Count   *int64    `json:"count"`
}

type securityCard struct {
	Kind      string        `json:"kind"`
	Key       string        `json:"key"`
	LastEvent securityEvent `json:"last_event"`
	Unread    int64         `json:"unread_count"`
}

func securityPreview(raw json.RawMessage) (*securityCard, error) {
	var event *struct {
		securityEvent
		Unread *int64 `json:"unread_count"`
	}
	if json.Unmarshal(raw, &event) != nil {
		return nil, invalidPreview
	}
	if event == nil {
		return nil, nil
	}
	if event.ID == nil || event.Count == nil || event.Unread == nil || event.Created.IsZero() {
		return nil, invalidPreview
	}
	switch event.Kind {
	case "approval_requested", "approval_granted", "approval_rejected", "emergency",
		"emergency_completed", "suspicious", "approval_changed", "factors_changed",
		"recovery_changed", "recovery_started", "recovery_waiting", "recovery_cancelled",
		"recovery_completed", "recovery_invite", "registration", "login", "login_failed",
		"logout", "session_revoked", "refresh_reuse":
		return &securityCard{Kind: "system", Key: "security", LastEvent: event.securityEvent, Unread: *event.Unread}, nil
	default:
		return nil, invalidPreview
	}
}

var invalidPreview = errors.New("invalid security preview")

func ValidatePreview(raw json.RawMessage) error {
	_, err := securityPreview(raw)
	return err
}

type Capabilities struct {
	IncludeSaved, SavedMessages, Forwarding, VoiceMessages bool
	VoiceTranscription, LocalVoiceTranscription            bool
}

type flags struct {
	Replies            bool `json:"replies"`
	Saved              bool `json:"saved_messages,omitempty"`
	Forwarding         bool `json:"forwarding,omitempty"`
	Voice              bool `json:"voice_messages,omitempty"`
	Transcription      bool `json:"voice_transcription,omitempty"`
	LocalTranscription bool `json:"local_voice_transcription,omitempty"`
}

func (p *Page) Render(system json.RawMessage, caps Capabilities) ([]byte, error) {
	preview, err := securityPreview(system)
	if err != nil {
		return nil, err
	}
	result := struct {
		Items        []*card       `json:"items"`
		System       *securityCard `json:"system"`
		Avatar       *uuid.UUID    `json:"own_avatar_id"`
		Capabilities flags         `json:"capabilities"`
	}{
		Items: p.items, System: preview, Avatar: p.avatar,
		Capabilities: flags{
			Replies: true, Saved: caps.IncludeSaved && caps.SavedMessages,
			Forwarding: caps.Forwarding, Voice: caps.VoiceMessages,
			Transcription:      caps.VoiceTranscription,
			LocalTranscription: caps.LocalVoiceTranscription,
		},
	}
	if !caps.IncludeSaved {
		result.Items = make([]*card, 0, len(p.items))
		for _, item := range p.items {
			if item.Kind != "saved" {
				result.Items = append(result.Items, item)
			}
		}
	}
	return json.Marshal(result)
}

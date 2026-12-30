// Package write executes authenticated message commands against chat_db.
package write

import (
	"crypto/sha256"
	"encoding/binary"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf8"

	"github.com/google/uuid"

	"simplechat/chat-read/shared"
)

type Mention struct {
	AccountID string `json:"account_id"`
	Start     int    `json:"start"`
	End       int    `json:"end"`
}

// Command carries canonical UUIDs validated by the HTTP adapter. The version
// refers to the source of a forward or the expected revision of an edit.
type Command struct {
	Op, Actor, ChatID, MembershipID, MessageID        string
	ClientID, Kind, Text, ReplyID, AssetID, StickerID string
	SourceChatID, SourceMembershipID, SourceMessageID string
	Version                                           int
	Mentions                                          []Mention
	IsCaption                                         bool
	Emoji                                             string
}

func normalize(value string, caption bool) (string, error) {
	s := strings.ReplaceAll(strings.ReplaceAll(value, "\r\n", "\n"), "\r", "\n")
	limit := 4096
	if caption {
		limit = 1024
	}
	if !utf8.ValidString(s) || strings.ContainsRune(s, 0) || utf8.RuneCountInString(s) > limit {
		return "", shared.Fail(422, "invalid_message_text")
	}
	// Match Python str.strip(), including the four information separators.
	if strings.TrimFunc(s, func(r rune) bool { return unicode.IsSpace(r) || r >= 0x1c && r <= 0x1f }) == "" {
		if caption {
			return "", nil
		}
		return "", shared.Fail(422, "invalid_message_text")
	}
	return s, nil
}

// Match existing submission_digest bytes across retries and owner switches.
// UUIDs are raw network-order bytes and offsets count normalized code points.
func (c *Command) prepare() ([]byte, error) {
	h := sha256.New()
	id := func(value string) error {
		parsed, err := uuid.Parse(value)
		if err != nil {
			return shared.Fail(422, "invalid_request")
		}
		h.Write(parsed[:])
		return nil
	}
	if c.Kind == "forward" {
		if c.SourceChatID == c.ChatID {
			return nil, shared.Fail(422, "invalid_forward")
		}
		h.Write([]byte("forward-v1"))
		for _, v := range []string{c.ChatID, c.MembershipID, c.SourceChatID, c.SourceMembershipID, c.SourceMessageID} {
			if err := id(v); err != nil {
				return nil, err
			}
		}
		h.Write([]byte(strconv.Itoa(c.Version)))
		return h.Sum(nil), nil
	}

	switch c.Kind {
	case "text", "photo", "video", "file", "sticker":
	case "voice":
		if c.Text != "" || len(c.Mentions) != 0 || c.StickerID != "" {
			return nil, shared.Fail(422, "invalid_message_text")
		}
	default:
		return nil, shared.Fail(422, "invalid_request")
	}
	value, err := normalize(c.Text, c.Kind != "text")
	if err != nil {
		return nil, err
	}
	c.Text = value
	h.Write([]byte(c.Kind + "\x00"))
	if err := id(c.ChatID); err != nil {
		return nil, err
	}
	if c.Kind == "text" {
		h.Write([]byte(value))
		n := utf8.RuneCountInString(value)
		for _, m := range c.Mentions {
			if m.Start < 0 || m.End <= m.Start || m.End > n {
				return nil, shared.Fail(422, "invalid_mentions")
			}
			h.Write([]byte{0})
			if err := id(m.AccountID); err != nil {
				return nil, err
			}
			var span [8]byte
			binary.BigEndian.PutUint32(span[:4], uint32(m.Start))
			binary.BigEndian.PutUint32(span[4:], uint32(m.End))
			h.Write(span[:])
		}
	} else {
		if c.AssetID != "" {
			if err := id(c.AssetID); err != nil {
				return nil, err
			}
		} else {
			h.Write([]byte(c.StickerID))
		}
		h.Write([]byte("\x00" + value))
	}
	if c.ReplyID != "" {
		body := h.Sum(nil)
		h.Reset()
		h.Write([]byte("reply\x00"))
		if err := id(c.ReplyID); err != nil {
			return nil, err
		}
		h.Write(body)
	}
	return h.Sum(nil), nil
}

func activeSticker(id string) bool {
	// Keep in sync with media.domain.ACTIVE, not the historical catalog.
	switch id {
	case "sun", "love", "moon", "wink", "cheer", "surprise":
		return true
	}
	return false
}

func validEmoji(id string) bool {
	switch id {
	case "like", "heart", "laugh", "wow", "sad", "fire", "clap", "thanks":
		return true
	}
	return false
}

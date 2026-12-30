package server

import (
	"encoding/json/jsontext"
	"encoding/json/v2"
	"io"
	"mime"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"unicode/utf8"

	"github.com/google/uuid"

	"simplechat/chat-read/shared"
	"simplechat/chat-write/internal/write"
)

var (
	invalid      = shared.Fail(422, "invalid_request")
	sticker      = regexp.MustCompile("^[a-z0-9_-]{1,40}$")
	offsetString = regexp.MustCompile("^[+-]?[0-9]+(_[0-9]+)*([.]0+)?$")
)

func identifier(v string) string {
	if uuid.Validate(v) != nil {
		return ""
	}
	id, err := uuid.Parse(v)
	if err != nil {
		return ""
	}
	return id.String()
}

// Consume every allowed field exactly once. Remaining keys are forbidden.
type fields map[string]jsontext.Value

func (f fields) take(key string) jsontext.Value {
	b := f[key]
	delete(f, key)
	return b
}

func (f fields) str(key string) string {
	var v string
	if json.Unmarshal(f.take(key), &v) != nil {
		return ""
	}
	return v
}

func (f fields) id(key string) string { return identifier(f.str(key)) }

func (f fields) version(key string) int {
	var v int
	if json.Unmarshal(f.take(key), &v) != nil {
		return 0
	}
	return v
}

// Pydantic's Mention offsets use integer coercion. Content versions stay strict.
func mentionOffset(raw jsontext.Value) (int, bool) {
	switch raw.Kind() {
	case 't':
		return 1, true
	case 'f':
		return 0, true
	case '0':
		n, err := strconv.Atoi(string(raw))
		if err == nil {
			return n, true
		}
		v, err := strconv.ParseFloat(string(raw), 64)
		return int(v), err == nil && v == float64(int(v))
	case '"':
		var s string
		if json.Unmarshal(raw, &s) != nil {
			return 0, false
		}
		s = strings.TrimSpace(s)
		if !offsetString.MatchString(s) {
			return 0, false
		}
		whole, _, _ := strings.Cut(s, ".")
		n, err := strconv.Atoi(strings.ReplaceAll(whole, "_", ""))
		return n, err == nil
	}
	return 0, false
}

func (f fields) mentions(c *write.Command) bool {
	b := f.take("mentions")
	if b == nil {
		return true
	}
	var items []fields
	if json.Unmarshal(b, &items, jsontext.AllowDuplicateNames(true)) != nil || items == nil || len(items) > 820 {
		return false
	}
	for _, item := range items {
		id := item.id("account_id")
		start, validStart := mentionOffset(item.take("start"))
		end, validEnd := mentionOffset(item.take("end"))
		if id == "" || !validStart || !validEnd {
			return false
		}
		c.Mentions = append(c.Mentions, write.Mention{AccountID: id, Start: start, End: end})
	}
	return true
}

func (f fields) text(c *write.Command) bool {
	if b := f.take("text"); string(b) == "null" || json.Unmarshal(b, &c.Text) != nil {
		return false
	}
	if c.Op == "send" {
		c.Text = strings.ReplaceAll(strings.ReplaceAll(c.Text, "\r\n", "\n"), "\r", "\n")
		if c.Text == "" || utf8.RuneCountInString(c.Text) > 4096 {
			return false
		}
	} else if utf8.RuneCountInString(c.Text) > 8192 {
		return false
	}
	return f.mentions(c)
}

func (f fields) caption(c *write.Command) bool {
	b := f.take("caption")
	if b == nil {
		return c.Op == "send"
	}
	return json.Unmarshal(b, &c.Text) == nil && utf8.RuneCountInString(c.Text) <= 2048
}

func (f fields) decode(c *write.Command) bool {
	if c.Op == "edit" {
		c.Version = f.version("expected_version")
		if c.Version < 1 {
			return false
		}
		_, c.IsCaption = f["caption"]
		if c.IsCaption {
			return f.caption(c)
		}
		return f.text(c)
	}
	c.Kind = f.str("kind")
	c.ClientID = f.id("client_message_id")
	if c.ClientID == "" {
		return false
	}
	if c.Kind == "forward" {
		c.SourceChatID = f.id("source_chat_id")
		c.SourceMembershipID = f.id("source_membership_id")
		c.SourceMessageID = f.id("source_message_id")
		c.Version = f.version("source_content_version")
		return c.SourceChatID != "" && c.SourceMembershipID != "" && c.SourceMessageID != "" && c.Version > 0
	}
	if b := f["reply_to_message_id"]; b != nil {
		if string(b) == "null" {
			delete(f, "reply_to_message_id")
		} else {
			c.ReplyID = f.id("reply_to_message_id")
			if c.ReplyID == "" {
				return false
			}
		}
	}
	switch c.Kind {
	case "text":
		return f.text(c)
	case "photo", "video", "file", "voice":
		c.AssetID = f.id("asset_id")
		return c.AssetID != "" && (c.Kind == "voice" || f.caption(c))
	case "sticker":
		c.StickerID = f.str("sticker_id")
		return sticker.MatchString(c.StickerID)
	}
	return false
}

// Read the bounded body before reserving a send slot or resolving a session.
// Like FastAPI, reject broken JSON here and validate the schema after auth.
func readFields(r *http.Request, op string) (fields, error) {
	if op != "send" && op != "edit" {
		return nil, nil
	}
	const limit = 1 << 20
	body, err := io.ReadAll(io.LimitReader(r.Body, limit+1))
	if err != nil || len(body) > limit {
		return nil, invalid
	}
	if len(body) == 0 {
		return nil, nil
	}
	if raw := r.Header.Get("Content-Type"); raw != "" {
		mimeType, _, err := mime.ParseMediaType(raw)
		if err != nil || mimeType != "application/json" && !(strings.HasPrefix(mimeType, "application/") && strings.HasSuffix(mimeType, "+json")) {
			return nil, nil
		}
	}
	// JSON v2 rejects malformed UTF-8 and unpaired UTF-16 escapes without
	// replacing them with U+FFFD. Python keeps the last value of duplicate keys.
	opts := jsontext.AllowDuplicateNames(true)
	raw := jsontext.Value(body)
	if raw.Kind() != '{' {
		if !raw.IsValid(opts) {
			return nil, invalid
		}
		return nil, nil
	}
	var f fields
	if json.Unmarshal(raw, &f, opts) != nil {
		return nil, invalid
	}
	return f, nil
}

func (f fields) command(r *http.Request, op, actor string) (write.Command, error) {
	c := write.Command{Actor: actor, Op: op, MembershipID: identifier(r.Header.Get("X-Membership-Id"))}
	if c.MembershipID == "" {
		return c, invalid
	}
	if op == "send" {
		c.ChatID = identifier(r.PathValue("chat_id"))
		if c.ChatID == "" {
			return c, invalid
		}
	} else {
		c.MessageID = identifier(r.PathValue("message_id"))
		if c.MessageID == "" {
			return c, invalid
		}
		if op != "edit" {
			c.Emoji = r.PathValue("emoji_id")
			return c, nil
		}
	}
	if !f.decode(&c) || len(f) != 0 {
		return c, invalid
	}
	return c, nil
}

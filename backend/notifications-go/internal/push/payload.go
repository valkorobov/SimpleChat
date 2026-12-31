package push

import (
	"bytes"
	"crypto/ecdh"
	"crypto/hpke"
	"encoding/base64"
	"encoding/json"
	"maps"
	"regexp"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf8"

	"github.com/google/uuid"
)

var (
	media = map[string]string{
		"voice": "Голосовое сообщение", "photo": "Фото", "video": "Видео", "file": "Файл", "sticker": "Стикер",
	}
	link       = regexp.MustCompile(`(?i)https?://`)
	htmlPart   = regexp.MustCompile(`(?is)<[a-z][\pL\pN_-]*(?:\s[^>]*)?>.*?</[a-z][\pL\pN_-]*\s*>|<[a-z!/?][^>]*>?`)
	deviceName = regexp.MustCompile(`^(?:iPhone|iPad|(?:Safari|Chrome|Edge|Firefox|Opera|Браузер)(?: на (?:macOS|iOS|iPadOS|Android|Windows|ChromeOS|Linux))?)$`)
)

func continuation(c rune) bool {
	return unicode.IsMark(c) || c == '\u200d' || c >= 0x1f3fb && c <= 0x1f3ff || c >= 0xe0020 && c <= 0xe007f
}

func truncate(text string, limit int) string {
	if utf8.RuneCountInString(text) <= limit {
		return text
	}
	runes := []rune(text)
	end := limit - 1
	for end > 0 && (continuation(runes[end]) || runes[end-1] == '\u200d') {
		end--
	}
	start := end
	for start > 0 && runes[start-1] >= 0x1f1e6 && runes[start-1] <= 0x1f1ff {
		start--
	}
	end -= (end - start) % 2
	return strings.TrimRightFunc(string(runes[:end]), unicode.IsSpace) + "…"
}

func line(text string, limit int, fallback string) string {
	if strings.Contains(text, "<") && link.MatchString(text) {
		text = htmlPart.ReplaceAllStringFunc(text, func(fragment string) string {
			if link.MatchString(fragment) {
				return " "
			}
			return fragment
		})
	}
	words := strings.Fields(text)
	var visible []string
	for _, word := range words {
		clean := strings.Map(func(c rune) rune {
			if unicode.Is(unicode.C, c) && !continuation(c) {
				return -1
			}
			return c
		}, word)
		if clean != "" && !link.MatchString(clean) {
			visible = append(visible, clean)
		}
	}
	if len(visible) == 0 {
		return fallback
	}
	return truncate(strings.Join(visible, " "), limit)
}

func CallDisplay(caller string, video bool) map[string]string {
	title := "Входящий аудиозвонок"
	if video {
		title = "Входящий видеозвонок"
	}
	return map[string]string{"title": title, "body": line(caller, 80, "SimpleChat")}
}

type fields struct {
	Title string `json:"title"`
	Body  string `json:"body"`
}

// Chat owns link and mention detection. Only its sanitized projection reaches
// Notifications. Keep arbitrary projection fields out of both wire formats.
type messageContent struct {
	Author     *string `json:"author"`
	GroupTitle *string `json:"group_title"`
	Kind       *string `json:"kind"`
	Text       *string `json:"text"`
	Reply      *bool   `json:"is_reply"`
	Link       *bool   `json:"has_link"`
}

func (m messageContent) display(limit int) fields {
	author := line(*m.Author, 80, "Участник")
	title := author
	var labels []string
	if m.GroupTitle != nil && *m.GroupTitle != "" {
		title = line(*m.GroupTitle, 100, "Группа")
		labels = append(labels, author)
	}
	if *m.Reply {
		labels = append(labels, "Ответ")
	}
	label := media[*m.Kind]
	if label != "" {
		labels = append(labels, label)
	}
	if *m.Link {
		labels = append(labels, "Ссылка")
	}
	text := line(*m.Text, limit, "")
	if text == "" && !*m.Reply && !*m.Link && label == "" {
		text = "Новое сообщение"
	}
	body := strings.Join(labels, " · ")
	if body != "" && text != "" {
		body += " — "
	}
	return fields{title, body + text}
}

func display(kind string, content json.RawMessage) (fields, *messageContent, error) {
	switch kind {
	case "message":
		var m messageContent
		if json.Unmarshal(content, &m) == nil && m.Author != nil && m.Kind != nil && m.Text != nil && m.Link != nil && m.Reply != nil {
			return m.display(160), &m, nil
		}
	case "membership":
		var c struct {
			Name   *string `json:"name"`
			Title  *string `json:"group_title"`
			Action string  `json:"action"`
		}
		if json.Unmarshal(content, &c) == nil && c.Name != nil && c.Title != nil && (c.Action == "joined" || c.Action == "removed") {
			body := "Состав группы изменился"
			if name := line(*c.Name, 80, ""); name != "" {
				if c.Action == "joined" {
					body = "Новый участник — " + name
				} else {
					body = name + " больше не в группе"
				}
			}
			return fields{line(*c.Title, 100, "Группа"), body}, nil, nil
		}
	case "security":
		var c struct {
			Device *string `json:"device"`
		}
		if json.Unmarshal(content, &c) == nil {
			body := "Если это не вы, проверьте устройства."
			if c.Device != nil && deviceName.MatchString(*c.Device) {
				body = *c.Device + ". " + body
			}
			return fields{"Новый вход в SimpleChat", body}, nil, nil
		}
	}
	return fields{}, nil, errPayload
}

func preview(neutral Payload, info string, key []byte, content fields, message *messageContent) Payload {
	point, err := ecdh.P256().NewPublicKey(key)
	if err != nil {
		return neutral
	}
	public, err := hpke.NewDHKEMPublicKey(point)
	if err != nil {
		return neutral
	}
	for {
		raw, _ := compact(content)
		ciphertext, err := hpke.Seal(public, hpke.HKDFSHA256(), hpke.AES256GCM(), []byte(info), raw)
		if err != nil {
			return neutral
		}
		result := maps.Clone(neutral)
		aps := maps.Clone(neutral["aps"].(Payload))
		aps["mutable-content"] = 1
		result["aps"] = aps
		result["preview"] = Payload{"version": 1, "ciphertext": base64.StdEncoding.EncodeToString(ciphertext)}
		if body, err := compact(result); err == nil && len(body) <= maxAPNS {
			return result
		}
		if message == nil || utf8.RuneCountInString(*message.Text) <= 64 {
			return neutral
		}
		content = message.display(64)
		message = nil
	}
}

// BuildPayload binds Web Push to the current revision, or seals a preview for
// the recipient's iOS extension. APNs always receives a neutral visible alert.
func BuildPayload(kind string, alert json.RawMessage, membership uuid.UUID, event int64, job, device uuid.UUID, revision string, detailed bool, previewKey []byte, account uuid.UUID) (Payload, error) {
	var projection struct {
		Chat    uuid.UUID       `json:"chat_id"`
		Login   *bool           `json:"login"`
		Content json.RawMessage `json:"content"`
	}
	if json.Unmarshal(alert, &projection) != nil || projection.Content == nil {
		return nil, errPayload
	}
	p := Payload{"kind": kind}
	var body, target string
	web := revision != ""
	switch kind {
	case "security":
		if projection.Login == nil || event <= 0 || web && event >= 1<<53 {
			return nil, errPayload
		}
		p["event_id"] = event
		if web {
			p["login"] = *projection.Login
		}
		target = strconv.FormatInt(event, 10)
		body = "Событие безопасности"
		if *projection.Login {
			body = "Новый вход в SimpleChat"
		}
	case "message", "membership":
		if projection.Chat == uuid.Nil || membership == uuid.Nil {
			return nil, errPayload
		}
		p["chat_id"] = projection.Chat.String()
		p["membership_id"] = membership.String()
		target = projection.Chat.String() + "|" + membership.String()
		body = "Новое сообщение"
		if kind == "membership" {
			body = "Состав группы изменился"
		}
	default:
		return nil, errPayload
	}
	if web {
		p["v"], p["job_id"], p["binding_id"], p["revision"] = 1, job.String(), device.String(), revision
	} else {
		p["aps"] = Payload{"alert": Payload{"body": body}, "sound": "default"}
	}
	if !detailed || bytes.Equal(projection.Content, []byte("null")) {
		return p, nil
	}
	view, message, err := display(kind, projection.Content)
	if err != nil {
		return nil, err
	}
	if web {
		p["title"], p["body"] = view.Title, view.Body
		return p, nil
	}
	if len(previewKey) != 65 || account == uuid.Nil {
		return p, nil
	}
	info := "simplechat.push.v1|" + account.String() + "|" + kind + "|" + target
	return preview(p, info, previewKey, view, message), nil
}

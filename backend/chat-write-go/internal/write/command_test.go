package write

import (
	"encoding/hex"
	"errors"
	"strings"
	"testing"

	"simplechat/chat-read/shared"
)

const (
	a = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
	b = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
	c = "cccccccc-cccc-cccc-cccc-cccccccccccc"
	d = "dddddddd-dddd-dddd-dddd-dddddddddddd"
	e = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
)

// Fixtures generated with messaging.domain and MessagingService.forward.
// A behavior change here would break replay of existing Python receipts.
func TestSubmissionCompatibility(t *testing.T) {
	const value = "🛰️\r\nПривет, @Alice"
	const caption = "тест\r\n  "
	mentions := []Mention{{b, 11, 17}}
	for _, tc := range []struct {
		cmd  Command
		want string
	}{
		{Command{Kind: "text", Text: value}, "5efb7ea7161db8bead5a61fde7e33cee92bed9268f476e436dca98df23fbf5e5"},
		{Command{Kind: "text", Text: value, ReplyID: c}, "94cf2f112e8830fbb7ee30d82cf513e52aad2c56876b782b33ccea4be1855a40"},
		{Command{Kind: "text", Text: value, Mentions: mentions}, "818a63f890eb5158bc5b94c12ddd05b81b9d6e2bf871f9882df3ca0860f5a4bd"},
		{Command{Kind: "text", Text: value, Mentions: mentions, ReplyID: c}, "1fc8c86c4690a5e3dbab2a75223b16e1997ec5881b970eaa97bb4e0749ab1a2c"},
		{Command{Kind: "sticker", StickerID: "sun"}, "5579a5c50b4c99f761b659a4f0f6d606287cebdac159e3c94b14b009a7266d00"},
		{Command{Kind: "file", Text: caption, AssetID: b}, "deebccea3be8b60de5ed91ba2e5feb04f63b582ae0e5e5d2ed41e6fdd19a6dc3"},
		{Command{Kind: "photo", Text: caption, AssetID: b}, "257e7ebadf602604687cdb04183eade9be25f52c8303584e5b449e1bd46fc952"},
		{Command{Kind: "video", Text: caption, AssetID: b}, "f2385ce880584fe81f79c9c2fdac192a0dcf6a6eebb4b699584f08b0e2f64eec"},
		{Command{Kind: "voice", AssetID: b}, "aaf0b120b6a079c1a4afb7bc3fb178f00aff70dfad3907dc6540ec5071574592"},
		{Command{Kind: "forward", MembershipID: b, SourceChatID: c, SourceMembershipID: d, SourceMessageID: e, Version: 12}, "1cd9b3a685753084bed703b850e1d15900cd0db9796f8d5adebaadb0e9a0655d"},
	} {
		tc.cmd.ChatID = a
		got, err := tc.cmd.prepare()
		if err != nil || hex.EncodeToString(got) != tc.want {
			t.Errorf("%s submission = %x, %v, want %s", tc.cmd.Kind, got, err, tc.want)
		}
	}
}

func TestNormalization(t *testing.T) {
	for _, tc := range []struct {
		value   string
		caption bool
		want    string
		ok      bool
	}{
		{"Привет\r\nмир\r! ", false, "Привет\nмир\n! ", true},
		{"\u001c \r ", false, "", false},
		{"\u001c \r ", true, "", true},
		{"X\x00", true, "", false},
		{"\xff", false, "", false},
		{strings.Repeat("😀", 4096), false, strings.Repeat("😀", 4096), true},
		{strings.Repeat("😀", 4097), false, "", false},
		{strings.Repeat("😀", 1024), true, strings.Repeat("😀", 1024), true},
		{strings.Repeat("😀", 1025), true, "", false},
	} {
		got, err := normalize(tc.value, tc.caption)
		if got != tc.want || (err == nil) != tc.ok {
			t.Errorf("normalize(%q, %t)=%q,%v", tc.value, tc.caption, got, err)
		}
	}
}

func TestMentions(t *testing.T) {
	old := []Mention{{a, 0, 6}}
	now := map[string]string{b: "alice"}
	for _, tc := range []struct {
		mentions []Mention
		ok       bool
	}{
		{[]Mention{{a, 2, 8}, {b, 9, 15}}, true}, // old link once, then the new owner
		{[]Mention{{a, 2, 8}, {a, 9, 15}}, false},
		{[]Mention{{b, 2, 8}, {b, 9, 15}}, true},
		{[]Mention{{b, 9, 15}, {b, 2, 8}}, false},
		{[]Mention{{a, 2, 8}, {b, 2, 8}}, false},
		{[]Mention{{b, 3, 9}}, false}, // offset counted in UTF-16
		{[]Mention{{b, -1, 8}}, false},
		{[]Mention{{b, 2, 16}}, false},
		{[]Mention{{b, 8, 8}}, false},
	} {
		err := validateMentions("😀 @Alice @alice", tc.mentions, now, "@Alice", old)
		if (err == nil) != tc.ok {
			t.Errorf("%v returned %v", tc.mentions, err)
		}
	}
}

func TestEarlyErrors(t *testing.T) {
	for _, tc := range []struct {
		cmd  Command
		code string
	}{
		{Command{Op: "send", Kind: "forward", ChatID: a, SourceChatID: a}, "invalid_forward"},
		{Command{Op: "send", Kind: "voice", Text: "!"}, "invalid_message_text"},
		{Command{Op: "send", Kind: "text", Text: "\n"}, "invalid_message_text"},
		{Command{Op: "send", Kind: "text", Text: "x", ChatID: a, Mentions: []Mention{{b, 0, 2}}}, "invalid_mentions"},
		{Command{Op: "react", Emoji: "plus"}, "invalid_emoji"},
		{Command{Op: "bad"}, "invalid_request"},
	} {
		_, _, err := (Engine{}).Execute(t.Context(), tc.cmd)
		var failure *shared.Error
		if !errors.As(err, &failure) || failure.Status != 422 || failure.Code != tc.code {
			t.Errorf("got %v, want %s", err, tc.code)
		}
	}
}

func TestCatalogue(t *testing.T) {
	for _, id := range []string{"sun", "love", "moon", "wink", "cheer", "surprise"} {
		if !activeSticker(id) || validEmoji(id) {
			t.Errorf("unknown sticker %q", id)
		}
	}
	for _, id := range []string{"like", "heart", "laugh", "wow", "sad", "fire", "clap", "thanks"} {
		if !validEmoji(id) || activeSticker(id) {
			t.Errorf("unknown emoji %q", id)
		}
	}
}

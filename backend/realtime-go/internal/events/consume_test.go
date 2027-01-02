package events

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/twmb/franz-go/pkg/kgo"
)

const id = "11111111-2222-4333-8444-555555555555"

func record(topic, kind, body string) *kgo.Record {
	value := fmt.Sprintf(`{"event_id":%q,"key":%q,"kind":%q,"topic":%q,"payload":%s,"created_at":"2026-12-31T12:15:42Z"}`, id, id, kind, topic, body)
	return &kgo.Record{Topic: topic, Partition: 2, Offset: 14, Key: []byte(id), Value: []byte(value)}
}

type fakeBroker struct {
	committed             []*kgo.Record
	letters               []*kgo.Record
	produceErr, commitErr error
}

func (b *fakeBroker) CommitRecords(_ context.Context, r ...*kgo.Record) error {
	if b.commitErr == nil {
		b.committed = append(b.committed, r...)
	}
	return b.commitErr
}
func (b *fakeBroker) ProduceSync(_ context.Context, r ...*kgo.Record) kgo.ProduceResults {
	b.letters = append(b.letters, r...)
	return kgo.ProduceResults{{Record: r[0], Err: b.produceErr}}
}

type signals struct {
	hints []string
	fail  int
}

func (s *signals) publish(_ context.Context, payload []byte) error {
	s.hints = append(s.hints, string(payload))
	if len(s.hints) == s.fail {
		return errors.New("unavailable")
	}
	return nil
}

func setup(t *testing.T) (*Consumer, *signals, *fakeBroker) {
	t.Helper()
	t.Setenv("SIMPLECHAT_KAFKA_FETCH_WAIT_MS", "1000")
	s := &signals{}
	c, err := New([]string{"kafka:9092"}, strings.Repeat("00", 32), s.publish)
	if err != nil || c.wait != time.Second {
		t.Fatal(err)
	}
	t.Cleanup(c.Close)
	return c, s, &fakeBroker{}
}

func TestRouting(t *testing.T) {
	c, s, b := setup(t)
	for _, test := range []struct{ topic, kind, body, want string }{
		{chat, "chat.changed", `{"seq":9223372036854775807}`, id + ":9223372036854775807"},
		{chat, "user.changed", "{}", "user:" + id},
		{identity, "user.changed", "{}", "user:" + id},
		{identity, "session.revoked", "{}", "user:" + id},
		{identity, "profile.changed", `{"profile_version":2}`, "user:" + id},
		{identity, "profile.changed", `{"profile_version":9223372036854775808}`, "user:" + id},
		{identity, "profile.changed", `{"profile_version":1}`, ""},
		{identity, "profile.changed", `{"profile_version":"2"}`, ""},
		{identity, "profile.changed", `{"profile_version":2.0}`, ""},
		{identity, "profile.changed", `{"profile_version":true}`, ""},
		{identity, "profile.changed", `{}`, ""},
	} {
		s.hints = nil
		if err := c.deliver(t.Context(), b, record(test.topic, test.kind, test.body)); err != nil ||
			len(b.letters) != 0 || strings.Join(s.hints, ",") != test.want {
			t.Fatalf("%+v signals %v letters %d err %v", test, s.hints, len(b.letters), err)
		}
	}
	const source = "00-11111111111111111111111111111111-2222222222222222-01"
	traced := record(identity, "user.changed", "{}")
	traced.Headers = []kgo.RecordHeader{{Key: "traceparent", Value: []byte(source)}}
	if c.deliver(t.Context(), b, traced) != nil || !slices.Equal(s.hints, []string{"user:" + id + "|" + source}) {
		t.Fatal(s.hints)
	}
}

func TestMalformedEnvelopeAndSequence(t *testing.T) {
	c, s, b := setup(t)
	wrongKey := record(chat, "user.changed", "{}")
	wrongKey.Key = []byte("secret-key")
	noZone := record(chat, "user.changed", "{}")
	noZone.Value = bytes.Replace(noZone.Value, []byte("42Z"), []byte("42"), 1)
	for _, r := range []*kgo.Record{
		wrongKey, noZone, {Topic: chat, Value: []byte("secret-data")}, record(chat, "session.revoked", "{}"),
		record(chat, "profile.changed", "{}"), record(identity, "chat.changed", `{"seq":1}`),
		record(identity, "user.changed", "null"), record(identity, "unknown", "{}"),
	} {
		if err := c.deliver(t.Context(), b, r); err != nil {
			t.Fatal(err)
		}
		letter := b.letters[len(b.letters)-1]
		src, raw, err := openLetter(c.key, letter)
		if err != nil || src.Attempts != 1 || src.Reason != "invalid_record" || !bytes.Equal(raw.Key, r.Key) ||
			!bytes.Equal(raw.Value, r.Value) || bytes.Contains(letter.Value, []byte("secret")) {
			t.Fatal("bad letter", err)
		}
	}
	for _, seq := range []string{"0", "-1", "1.0", `"123"`, "true", "9223372036854775808", "null"} {
		e, err := decode(record(chat, "chat.changed", `{"seq":`+seq+`}`))
		if err != nil || !errors.Is(c.forward(t.Context(), e), invalidSequence) {
			t.Fatal(seq, err)
		}
	}
	if err := c.partition(t.Context(), b, []*kgo.Record{record(chat, "chat.changed", "{}")}); err != nil {
		t.Fatal(err)
	}
	src, _, err := openLetter(c.key, b.letters[len(b.letters)-1])
	if err != nil || src.Attempts != 3 || src.Reason != "handler_failed" || len(s.hints) != 0 || len(b.committed) != 1 {
		t.Fatal("missing handler retries", err)
	}
}

func TestPartitionReplayAfterOutage(t *testing.T) {
	first, second := record(chat, "user.changed", "{}"), record(chat, "chat.changed", `{"seq":3}`)
	second.Offset = 16
	for _, stage := range []string{"redis", "dlq", "commit", "cancelled"} {
		t.Run(stage, func(t *testing.T) {
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			c, s, b := setup(t)
			batch := []*kgo.Record{first, second}
			switch stage {
			case "redis":
				s.fail = 2
			case "dlq":
				b.produceErr = errors.New("unavailable")
				batch[1] = &kgo.Record{Topic: chat, Partition: 2, Offset: 16}
			case "commit":
				b.commitErr = errors.New("unavailable")
			case "cancelled":
				c.publish = func(context.Context, []byte) error { cancel(); return nil }
			}
			if c.partition(ctx, b, batch) == nil || len(b.committed) != 0 || (stage != "dlq" && len(b.letters) != 0) {
				t.Fatal("advanced past failed publish or cancellation")
			}
			b.produceErr, b.commitErr = nil, nil
			c.publish = s.publish
			start := len(s.hints)
			if err := c.partition(t.Context(), b, batch); err != nil || !slices.Equal(b.committed, []*kgo.Record{batch[1]}) ||
				s.hints[start] != "user:"+id {
				t.Fatal("failed replay", err)
			}
			if stage == "dlq" && (len(b.letters) != 2 || !bytes.Equal(b.letters[0].Key, b.letters[1].Key)) {
				t.Fatal("changed DLQ identifier")
			}
		})
	}
}

func TestConfiguration(t *testing.T) {
	c, s, _ := setup(t)
	for _, args := range [][]string{{}, {"erase", group, "0", "0"}, {"show", "other", "0", "0"}, {"show", group, "0", "-1"}} {
		if c.Replay(t.Context(), args, io.Discard) == nil {
			t.Fatal("invalid replay")
		}
	}
	key := strings.Repeat("00", 32)
	for _, k := range []string{"", "x", key[2:], key + "00"} {
		if _, err := New(c.seeds, k, s.publish); err == nil {
			t.Fatal("invalid DLQ key")
		}
	}
	t.Setenv("SIMPLECHAT_KAFKA_FETCH_WAIT_MS", "10")
	if _, err := New(c.seeds, key, s.publish); err == nil {
		t.Fatal("invalid fetch wait")
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if err := c.Run(ctx); err != nil || c.Ready() {
		t.Fatal("cancelled consumer")
	}
}

func TestReplayOnlyReportsSuccessAfterRedisAcceptsHint(t *testing.T) {
	c, s, _ := setup(t)
	event := record(chat, "chat.changed", `{"seq":42}`)
	letter, err := seal(t.Context(), c.key, event, 3, "handler_failed")
	if err != nil {
		t.Fatal(err)
	}
	var out bytes.Buffer
	if err := c.inspect(t.Context(), "show", letter, &out); err != nil || len(s.hints) != 0 {
		t.Fatal("show must not publish hints", err)
	}
	s.fail = 1
	if err := c.inspect(t.Context(), "replay", letter, &out); err == nil || strings.Contains(out.String(), "Replayed") {
		t.Fatal("failed replay reported success")
	}
	if err := c.inspect(t.Context(), "replay", letter, &out); err != nil ||
		!slices.Equal(s.hints, []string{id + ":42", id + ":42"}) || strings.Count(out.String(), "Replayed") != 1 {
		t.Fatal("replay did not recover", err)
	}
	if strings.Contains(out.String(), id) || strings.Contains(out.String(), "chat.changed") {
		t.Fatal("replay output exposed event data")
	}
}

func TestPythonLetter(t *testing.T) {
	// Produced by bootstrap.dead_letters.Letter.seal with bytes(32).
	c, s, _ := setup(t)
	r := kgo.Record{Topic: dlq, Key: []byte("fb391102954689211e40fe155325c75fc703786718e3959fec066e79eefe24cc"),
		Value: []byte(`{"source":{"group":"realtime.v1","topic":"chat.events.v1","partition":2,"offset":14,"failed_at":"2026-12-31T12:15:45.300000Z","attempts":3,"reason":"handler_failed","traceparent":null},"sealed":"pIcfgZCLrnP2IAxyfHoqRnzykOoFXLcWlJea8P6t8Gnfaj8lJEBT/tvY4BqRSvr3HbCWMxslV8slSh9ijgNlLYfrHY1uBNkS1ysSq9vtiKKYZ6GQPUz49jeg5/K81Ca8OXwiyh2iJNqHHJlzDTz07MPEKTa3speAcCnbeRumSHAMcYhBb1XfXUTd5E2+ZcNmnvlof5+HVuBox2QXWuKN18k31etZQKOfu0frU6f1mR0oxseDA0sykjbk/zcIW7eC2iTcvWyl3W8cknBGeyRmiwMmfd+sqBTiwFBKWaA6jmMDL7SkYnyeuyUd6i7B7VEieznMx6D6cyA9BZ9Ju/oVmyuqbI1Ioq8UWI7FzGlLG4H7ltPU1/d5WrLKEeLUcPFkxXQqqNYp0xq3"}`)}
	var out bytes.Buffer
	if err := c.inspect(t.Context(), "show", &r, &out); err != nil || strings.Contains(out.String(), id) || len(s.hints) != 0 {
		t.Fatal(err)
	}
	if err := c.inspect(t.Context(), "replay", &r, &out); err != nil || !slices.Equal(s.hints, []string{id + ":9223372036854775807"}) {
		t.Fatal(err)
	}
	for _, before := range []string{"realtime.v1", "chat.events.v1", "handler_failed", "pIcfgZ", "12:15:45"} {
		changed := r
		changed.Value = bytes.Replace(r.Value, []byte(before), []byte("x"+before[1:]), 1)
		if _, _, err := openLetter(c.key, &changed); err == nil {
			t.Fatal("modified letter accepted", before)
		}
	}
}

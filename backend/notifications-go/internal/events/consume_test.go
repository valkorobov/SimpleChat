package events

import (
	"bytes"
	"context"
	"errors"
	"io"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/twmb/franz-go/pkg/kgo"

	"simplechat/notifications/internal/core"
)

type fakeBroker struct {
	letters, commits []*kgo.Record
	failAt           int
}

func (b *fakeBroker) CommitRecords(_ context.Context, r ...*kgo.Record) error {
	b.commits = append(b.commits, r...)
	return nil
}
func (b *fakeBroker) ProduceSync(_ context.Context, r ...*kgo.Record) kgo.ProduceResults {
	b.letters = append(b.letters, r...)
	var err error
	if b.failAt == len(b.letters) {
		err = errors.New("broker unavailable")
	}
	return kgo.ProduceResults{{Record: r[0], Err: err}}
}

func TestCommitAfterQuarantine(t *testing.T) {
	records := []*kgo.Record{
		{Topic: commands, Key: []byte("hidden-key"), Value: []byte("hidden-value"), Offset: 6},
		{Topic: commands, Offset: 7},
	}
	for _, failAt := range []int{0, 2} {
		broker := &fakeBroker{failAt: failAt}
		s := &core.Service{DLQKey: make([]byte, 32)}
		err := (consumer{service: s, broker: broker}).partition(t.Context(), records)
		if failAt == 0 {
			if err != nil || len(broker.commits) != 1 || broker.commits[0] != records[1] {
				t.Fatal("missing last commit", err)
			}
		} else if err == nil || len(broker.commits) != 0 {
			t.Fatal("committed despite ambiguous quarantine")
		}
		if len(broker.letters) != 2 {
			t.Fatal("missing quarantine")
		}
		for i, letter := range broker.letters {
			source, raw, err := openLetter(s.DLQKey, letter)
			if err != nil || source.Attempts != 1 || source.Reason != "invalid_record" ||
				source.Offset != records[i].Offset || !bytes.Equal(raw.Key, records[i].Key) || !bytes.Equal(raw.Value, records[i].Value) {
				t.Fatal("wrong letter", err)
			}
			var out bytes.Buffer
			if err := inspect(t.Context(), s, "show", letter, &out); err != nil || strings.Contains(out.String(), "hidden") ||
				bytes.Contains(letter.Value, []byte("hidden")) {
				t.Fatal("unsafe letter", err)
			}
		}
	}
}

func TestPythonLetter(t *testing.T) {
	// Produced by bootstrap.dead_letters.Letter.seal with bytes(range(32)).
	key := make([]byte, 32)
	for i := range key {
		key[i] = byte(i)
	}
	r := kgo.Record{Topic: dlq, Key: []byte("d79eff91cef547b698a3611614635f808b131858c2158139be67dd0e1f4fde5a"),
		Value: []byte(`{"source":{"group":"notifications.v1","topic":"notification.commands.v1","partition":2,"offset":14,"failed_at":"2026-12-31T09:47:45.300000Z","attempts":1,"reason":"invalid_record","traceparent":null},"sealed":"1egtKnrtrROWNfq2B0T7A3cJg+WE6EtbnKcfPjdPzA8vPqYcgPWIWXl+kz5Snz8XmZrsAnxg3AwhEQ=="}`)}
	_, raw, err := openLetter(key, &r)
	if err != nil || string(raw.Key) != "original-key" || string(raw.Value) != "original-value" {
		t.Fatal("legacy letter", err)
	}
	for _, before := range []string{"notifications.v1", "notification.commands.v1", "invalid_record", "1egtKnrtrR", "09:47:45"} {
		modified := r
		modified.Value = bytes.Replace(r.Value, []byte(before), []byte("x"+before[1:]), 1)
		if _, _, err := openLetter(key, &modified); err == nil {
			t.Fatal("accepted modified letter", before)
		}
	}
	r.Key = []byte("wrong-position")
	if _, _, err := openLetter(key, &r); err == nil {
		t.Fatal("wrong identifier")
	}
}

func TestDecodeAndBatchFallback(t *testing.T) {
	a := uuid.New()
	valid := message(t, a)
	if _, err := decode(valid); err != nil {
		t.Fatal(err)
	}
	for _, alter := range []func(*kgo.Record){
		func(r *kgo.Record) { r.Topic = identity },
		func(r *kgo.Record) { r.Key = []byte(uuid.NewString()) },
		func(r *kgo.Record) {
			r.Value = bytes.Replace(r.Value, []byte("push.message"), []byte("user.changed"), 1)
		},
		func(r *kgo.Record) { r.Value = bytes.Replace(r.Value, []byte("Z"), nil, 1) },
		func(r *kgo.Record) { r.Value = nil },
	} {
		changed := *valid
		alter(&changed)
		if _, err := decode(&changed); !errors.Is(err, invalidRecord) {
			t.Fatal("accepted misrouted event")
		}
	}
	traced := message(t, a)
	traced.Headers = []kgo.RecordHeader{{Key: "traceparent", Value: []byte("invalid")}}
	c := consumer{service: &core.Service{}}
	for _, other := range []*kgo.Record{valid, traced, {Topic: commands}, sample(t, a, "push.message", map[string]any{})} {
		if ok, err := c.batch(t.Context(), []*kgo.Record{valid, other}); ok || err != nil {
			t.Fatal("expected per-record path")
		}
	}
}

func TestDependencyFailuresAndPosition(t *testing.T) {
	for _, err := range []error{context.Canceled, context.DeadlineExceeded, errors.New("unknown"), &pgconn.PgError{Code: "40001"}} {
		if recordError(err) {
			t.Fatal("dependency outage would be quarantined")
		}
	}
	if !recordError(&pgconn.PgError{Code: "23514"}) || !recordError(invalidTarget) {
		t.Fatal("invalid target should be retried")
	}
	for _, args := range [][]string{{}, {"show", "media", "0", "0"}, {"show", group, "-1", "1"}, {"replay", group, "0", "-1"}, {"erase", group, "0", "1"}} {
		if Replay(t.Context(), nil, args, io.Discard) == nil {
			t.Fatal("invalid CLI args")
		}
	}
}

func TestClosedPoolDoesNotAdvanceOffsets(t *testing.T) {
	// No network connection. A closed pool exercises the actual error path
	// from pgx through scheduling and both forms of partition processing.
	db, err := pgxpool.New(t.Context(), "postgres://localhost/unused?pool_min_conns=0")
	if err != nil {
		t.Fatal(err)
	}
	db.Close()
	s := &core.Service{DB: db, DLQKey: make([]byte, 32)}
	b := &fakeBroker{}
	c := consumer{service: s, broker: b}
	account := uuid.New()
	records := []*kgo.Record{message(t, account), message(t, account)}
	for n := 1; n <= len(records); n++ {
		if c.partition(t.Context(), records[:n]) == nil || len(b.commits) != 0 || len(b.letters) != 0 {
			t.Fatalf("database failure was acknowledged or quarantined for %d records", n)
		}
	}
}

func TestFetcherSettings(t *testing.T) {
	t.Setenv("SIMPLECHAT_KAFKA_FETCH_WAIT_MS", "1000")
	if wait, err := fetchWait(); err != nil || wait != time.Second {
		t.Fatal(wait, err)
	}
	t.Setenv("SIMPLECHAT_KAFKA_FETCH_WAIT_MS", "1")
	if _, err := fetchWait(); err == nil {
		t.Fatal("invalid wait")
	}
	t.Setenv("SIMPLECHAT_KAFKA_BOOTSTRAP_SERVERS", "kafka:9092, kafka:9093")
	seeds, err := brokers()
	if err != nil || len(seeds) != 2 || seeds[1] != "kafka:9093" {
		t.Fatal(seeds, err)
	}
}

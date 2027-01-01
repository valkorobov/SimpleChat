package events

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"os/exec"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/twmb/franz-go/pkg/kgo"

	"simplechat/profile/internal/core"
)

func sample(t *testing.T, id uuid.UUID, kind string, payload map[string]any) *kgo.Record {
	t.Helper()
	raw, err := json.Marshal(map[string]any{
		"event_id": uuid.New(), "key": id, "kind": kind, "topic": identity,
		"created_at": time.Now().UTC(), "payload": payload,
	})
	if err != nil {
		t.Fatal(err)
	}
	return &kgo.Record{Topic: identity, Key: []byte(id.String()), Value: raw}
}

func update(t *testing.T, id uuid.UUID, username string, version int64) *kgo.Record {
	t.Helper()
	return sample(t, id, "profile.changed", map[string]any{
		"username": username, "display_name": "Имя", "profile_version": version,
	})
}

func TestEnvelopeAndVersion(t *testing.T) {
	id := uuid.New()
	r := update(t, id, "alice", 3)
	e, err := decode(r)
	if err != nil {
		t.Fatal(err)
	}
	if row, err := e.entry(); err != nil || row.AccountID != id || row.Version != 3 || row.Username != "alice" || row.DisplayName != "Имя" {
		t.Fatal("invalid projection", err)
	}
	for _, change := range []func(*kgo.Record){
		func(r *kgo.Record) { r.Topic = "chat.events.v1" },
		func(r *kgo.Record) { r.Key = []byte(uuid.NewString()) },
		func(r *kgo.Record) { r.Value = bytes.Replace(r.Value, []byte("profile.changed"), []byte("unknown"), 1) },
		func(r *kgo.Record) { r.Value = bytes.Replace(r.Value, []byte("Z"), nil, 1) },
		func(r *kgo.Record) { r.Value = nil },
	} {
		bad := *r
		change(&bad)
		if _, err := decode(&bad); !errors.Is(err, invalidRecord) {
			t.Fatal("accepted invalid envelope")
		}
	}
	for key, bad := range map[string]string{
		"username": `"ALICE"`, "display_name": `""`, "extra": "1", "account_id": `"anonymous"`,
	} {
		old := e.Payload[key]
		e.Payload[key] = json.RawMessage(bad)
		if _, err := e.entry(); !errors.Is(err, invalidRecord) {
			t.Fatal("accepted bad field", key)
		}
		if old == nil {
			delete(e.Payload, key)
		} else {
			e.Payload[key] = old
		}
	}
	for _, bad := range []string{"0", "-1", "null", "1.5", "true", `"2"`, "9223372036854775808"} {
		e.Payload["profile_version"] = json.RawMessage(bad)
		if _, err := e.entry(); !errors.Is(err, invalidRecord) {
			t.Fatal("accepted invalid version", bad)
		}
	}
}

type fakeBroker struct {
	letters, commits []*kgo.Record
	unavailable      bool
}

func (b *fakeBroker) CommitRecords(_ context.Context, records ...*kgo.Record) error {
	b.commits = append(b.commits, records...)
	return nil
}

func (b *fakeBroker) ProduceSync(_ context.Context, records ...*kgo.Record) kgo.ProduceResults {
	b.letters = append(b.letters, records...)
	var err error
	if b.unavailable {
		err = errors.New("DLQ unavailable")
	}
	return kgo.ProduceResults{{Record: records[0], Err: err}}
}

func TestCommitAfterQuarantine(t *testing.T) {
	bad := &kgo.Record{Topic: identity, Key: []byte("private-key"), Value: []byte("private-body"), Offset: 6}
	records := []*kgo.Record{
		sample(t, uuid.New(), "session.revoked", map[string]any{}), bad,
		sample(t, uuid.New(), "user.changed", map[string]any{}),
	}
	records[0].Offset = 5
	records[2].Offset = 7
	for _, fail := range []bool{false, true} {
		b := &fakeBroker{unavailable: fail}
		s := &core.Service{DLQKey: make([]byte, 32)}
		err := (consumer{service: s, broker: b}).partition(t.Context(), records)
		if fail {
			if err == nil || len(b.commits) != 0 {
				t.Fatal("acknowledged failed quarantine")
			}
		} else if err != nil || len(b.commits) != 1 || b.commits[0] != records[2] {
			t.Fatal("did not commit full partition", err)
		}
		if len(b.letters) != 1 {
			t.Fatal("wrong number of invalid records")
		}
		letter := b.letters[0]
		source, raw, err := openLetter(s.DLQKey, letter)
		if err != nil || source.Reason != "invalid_record" || source.Attempts != 1 || source.Offset != 6 ||
			!bytes.Equal(raw.Key, bad.Key) || !bytes.Equal(raw.Value, bad.Value) {
			t.Fatal("wrong DLQ record", err)
		}
		var out bytes.Buffer
		if inspect(t.Context(), s, "show", letter, &out) != nil || strings.Contains(out.String(), "private-") || bytes.Contains(letter.Value, []byte("private-")) {
			t.Fatal("data leaked while inspecting quarantine")
		}
		if inspect(t.Context(), s, "replay", letter, io.Discard) == nil {
			t.Fatal("replayed malformed envelope")
		}
		for _, field := range []string{group, identity, "invalid_record", source.FailedAt} {
			r := *letter
			r.Value = bytes.Replace(letter.Value, []byte(field), []byte("x"+field[1:]), 1)
			if _, _, err := openLetter(s.DLQKey, &r); err == nil {
				t.Fatal("accepted modified DLQ source")
			}
		}
		letter.Key = []byte("wrong-position")
		if _, _, err := openLetter(s.DLQKey, letter); err == nil {
			t.Fatal("accepted wrong DLQ position")
		}
	}
}

func TestPythonLetterRoundTrip(t *testing.T) {
	python := os.Getenv("SIMPLECHAT_TEST_PROFILE_PYTHON")
	if python == "" {
		t.Skip("set SIMPLECHAT_TEST_PROFILE_PYTHON to check DLQ interoperability")
	}
	const verify = `
import sys
from simplechat.bootstrap.dead_letters import Letter
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
cipher = AESGCM(bytes(32))
letter = Letter.model_validate_json(sys.stdin.buffer.read())
key, value = letter.open(cipher, "profile.directory.v1", sys.argv[1].encode())
assert key == b"original-key" and value == b"original-value"
print(Letter.seal(cipher, letter.source, key, value).model_dump_json())
`
	key := make([]byte, 32)
	raw := &kgo.Record{Topic: identity, Key: []byte("original-key"), Value: []byte("original-value"), Offset: 16, Partition: 2}
	letter, err := seal(t.Context(), key, raw, 3, "handler_failed")
	if err != nil {
		t.Fatal(err)
	}
	cmd := exec.CommandContext(t.Context(), python, "-c", verify, string(letter.Key))
	cmd.Stdin = bytes.NewReader(letter.Value)
	cmd.Stderr = os.Stderr
	letter.Value, err = cmd.Output()
	if err != nil {
		t.Fatal(err)
	}
	o, r, err := openLetter(key, letter)
	if err != nil || o.Attempts != 3 || !bytes.Equal(raw.Key, r.Key) || !bytes.Equal(raw.Value, r.Value) {
		t.Fatal("Python letter could not be opened", err)
	}
}

func TestFailurePolicy(t *testing.T) {
	for _, err := range []error{context.Canceled, context.DeadlineExceeded, errors.New("unknown"), &pgconn.PgError{Code: "40001"}} {
		if recordError(err) {
			t.Fatal("dependency failure quarantined")
		}
	}
	if !recordError(core.ErrNotFound) || !recordError(&pgconn.PgError{Code: "23514"}) {
		t.Fatal("per-record error not retried")
	}
	for _, args := range [][]string{{}, {"show", "media", "0", "0"}, {"show", group, "-1", "1"}, {"replay", group, "0", "-1"}, {"erase", group, "0", "1"}} {
		if Replay(t.Context(), nil, args, io.Discard) == nil {
			t.Fatal("invalid CLI args")
		}
	}
	db, err := pgxpool.New(t.Context(), "postgres://localhost/unused?pool_min_conns=0")
	if err != nil {
		t.Fatal(err)
	}
	db.Close()
	s := &core.Service{DB: db, DLQKey: make([]byte, 32)}
	b := &fakeBroker{}
	c := consumer{service: s, broker: b}
	if c.partition(t.Context(), []*kgo.Record{update(t, uuid.New(), "alice", 2)}) == nil || len(b.commits) != 0 || len(b.letters) != 0 {
		t.Fatal("database failure was acknowledged or quarantined")
	}
}

func TestConsumerSettingsAndStop(t *testing.T) {
	t.Setenv("SIMPLECHAT_KAFKA_FETCH_WAIT_MS", "1")
	if _, err := fetchWait(); err == nil {
		t.Fatal("invalid wait")
	}
	t.Setenv("SIMPLECHAT_KAFKA_FETCH_WAIT_MS", "2000")
	if wait, err := fetchWait(); err != nil || wait != 2*time.Second {
		t.Fatal(wait, err)
	}
	t.Setenv("SIMPLECHAT_KAFKA_BOOTSTRAP_SERVERS", "kafka:9092, kafka:9093")
	if seeds, err := brokers(); err != nil || len(seeds) != 2 || seeds[1] != "kafka:9093" {
		t.Fatal(seeds, err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if err := Run(ctx, &core.Service{}); err != nil {
		t.Fatal(err)
	}
}

package events

import (
	"bytes"
	"context"
	"crypto/aes"
	"crypto/cipher"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	jsonv2 "encoding/json/v2"
	"errors"
	"fmt"
	"io"
	"log"
	"strconv"
	"time"

	"github.com/twmb/franz-go/pkg/kgo"

	"simplechat/notifications/internal/core"
)

const dlq = "delivery.dlq.v1"

var invalidLetter = errors.New("invalid Notifications dead letter")

// Field order is part of the v1 authenticated data: Python serializes the
// source with sorted keys, compact separators and an explicit null traceparent.
type origin struct {
	Attempts    int     `json:"attempts"`
	FailedAt    string  `json:"failed_at"`
	Group       string  `json:"group"`
	Offset      int64   `json:"offset"`
	Partition   int32   `json:"partition"`
	Reason      string  `json:"reason"`
	Topic       string  `json:"topic"`
	Traceparent *string `json:"traceparent"`
}

type letter struct {
	Source origin `json:"source"`
	Sealed []byte `json:"sealed"`
}

func (o origin) key() []byte {
	// The position uses the default Python JSON separators (including spaces).
	pos := fmt.Sprintf("[%q, %q, %d, %d]", o.Group, o.Topic, o.Partition, o.Offset)
	digest := sha256.Sum256([]byte(pos))
	return []byte(hex.EncodeToString(digest[:]))
}

func dlqCipher(key []byte) (cipher.AEAD, error) {
	if len(key) != 32 {
		return nil, invalidLetter
	}
	block, err := aes.NewCipher(key)
	if err != nil {
		return nil, invalidLetter
	}
	// Seal prepends the same 12-byte random nonce as Letter.seal in Python.
	return cipher.NewGCMWithRandomNonce(block)
}

func seal(ctx context.Context, key []byte, r *kgo.Record, attempt int, reason string) (*kgo.Record, error) {
	box, err := dlqCipher(key)
	if err != nil {
		return nil, err
	}
	now := time.Now().UTC().Truncate(time.Microsecond)
	failed := now.Format(time.RFC3339)
	if now.Nanosecond() != 0 {
		failed = now.Format("2006-01-02T15:04:05.000000Z")
	}
	source := origin{
		Group: group, Topic: r.Topic, Partition: r.Partition, Offset: r.Offset,
		FailedAt: failed, Attempts: attempt, Reason: reason,
	}
	if traceparent := parent(ctx); traceparent != "" {
		source.Traceparent = &traceparent
	}
	aad, err := json.Marshal(source)
	if err != nil {
		return nil, err
	}
	plain := binary.BigEndian.AppendUint32(make([]byte, 0, 4+len(r.Key)+len(r.Value)), uint32(len(r.Key)))
	plain = append(plain, r.Key...)
	plain = append(plain, r.Value...)
	body, err := json.Marshal(letter{Source: source, Sealed: box.Seal(nil, nil, plain, aad)})
	if err != nil {
		return nil, err
	}
	return &kgo.Record{Topic: dlq, Key: source.key(), Value: body}, nil
}

func openLetter(key []byte, r *kgo.Record) (origin, *kgo.Record, error) {
	var msg letter
	if r.Topic != dlq || jsonv2.Unmarshal(r.Value, &msg, jsonv2.RejectUnknownMembers(true)) != nil {
		return origin{}, nil, invalidLetter
	}
	o := msg.Source
	if o.Group != group || (o.Topic != commands && o.Topic != identity) ||
		o.Partition < 0 || o.Offset < 0 || o.Attempts < 1 ||
		(o.Reason != "invalid_record" && o.Reason != "handler_failed") || !bytes.Equal(o.key(), r.Key) {
		return origin{}, nil, invalidLetter
	}
	if _, err := time.Parse(time.RFC3339, o.FailedAt); err != nil {
		return origin{}, nil, invalidLetter
	}
	box, err := dlqCipher(key)
	if err != nil {
		return origin{}, nil, invalidLetter
	}
	aad, err := json.Marshal(o)
	if err != nil {
		return origin{}, nil, invalidLetter
	}
	data, err := box.Open(nil, nil, msg.Sealed, aad)
	if err != nil || len(data) < 4 || uint64(binary.BigEndian.Uint32(data)) > uint64(len(data)-4) {
		return origin{}, nil, invalidLetter
	}
	end := 4 + int(binary.BigEndian.Uint32(data))
	return o, &kgo.Record{Topic: o.Topic, Key: data[4:end], Value: data[end:]}, nil
}

func (c consumer) quarantine(ctx context.Context, r *kgo.Record, attempt int, reason string) error {
	record, err := seal(ctx, c.service.DLQKey, r, attempt, reason)
	if err != nil {
		return err
	}
	call, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	if err = c.broker.ProduceSync(call, record).FirstErr(); err != nil {
		return err
	}
	deadLetters.Add(ctx, 1, labels(r.Topic, "reason", reason))
	log.Printf("Notifications quarantined %s partition=%d offset=%d attempts=%d reason=%s", r.Topic, r.Partition, r.Offset, attempt, reason)
	return nil
}

// Replay reads exactly one position without joining a group. Never print
// decrypted data, broker errors, or details of the database statement.
func Replay(ctx context.Context, s *core.Service, args []string, w io.Writer) error {
	if len(args) != 4 || (args[0] != "show" && args[0] != "replay") || args[1] != group {
		return invalidLetter
	}
	partition, err := strconv.ParseInt(args[2], 10, 32)
	if err != nil || partition < 0 {
		return invalidLetter
	}
	offset, err := strconv.ParseInt(args[3], 10, 64)
	if err != nil || offset < 0 {
		return invalidLetter
	}
	seeds, err := brokers()
	if err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	client, err := kgo.NewClient(kgo.SeedBrokers(seeds...), kgo.FetchMaxPartitionBytes(2<<20),
		kgo.ConsumeResetOffset(kgo.NoResetOffset()),
		kgo.ConsumePartitions(map[string]map[int32]kgo.Offset{dlq: {int32(partition): kgo.NewOffset().At(offset)}}))
	if err != nil {
		return errors.New("invalid Kafka configuration")
	}
	batch := client.PollRecords(ctx, 1)
	client.Close()
	if batch.Err() != nil || batch.NumRecords() != 1 {
		return invalidLetter
	}
	r := batch.Records()[0]
	if r.Partition != int32(partition) || r.Offset != offset {
		return invalidLetter
	}
	return inspect(ctx, s, args[0], r, w)
}

func inspect(ctx context.Context, s *core.Service, action string, r *kgo.Record, w io.Writer) error {
	source, original, err := openLetter(s.DLQKey, r)
	if err != nil {
		return err
	}
	if err = json.NewEncoder(w).Encode(map[string]any{"action": action, "source": source}); err != nil {
		return err
	}
	if action == "show" {
		return nil
	}
	e, err := decode(original)
	if err != nil {
		return err
	}
	var traceparent string
	if source.Traceparent != nil {
		traceparent = *source.Traceparent
	}
	ctx, span := start(ctx, "kafka.replay", source.Topic, traceparent)
	defer span.End()
	if accept(ctx, s, e) != nil {
		return errors.New("Notifications replay failed")
	}
	_, err = fmt.Fprintln(w, "Replayed or already applied")
	return err
}

// Package events connects the durable jobs queue to the existing Media
// Kafka group. Neither the command nor the result contract depends on Go.
package events

import (
	"context"
	"encoding/json"
	jsonv2 "encoding/json/v2"
	"errors"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/twmb/franz-go/pkg/kgo"

	"simplechat/media/internal/jobs"
)

const (
	group      = jobs.Group
	commands   = "media.commands.v1"
	batchLimit = 100
)

var invalidRecord = errors.New("invalid or misrouted v1 event")

type Service struct {
	DB               *pgxpool.Pool
	DLQKey           []byte
	Execute          jobs.Execute
	ready, published jobs.Signal
}

func (s *Service) queue() jobs.Queue {
	return jobs.Queue{DB: s.DB, Execute: s.Execute, Ready: s.ready, Published: s.published}
}

type event struct {
	ID      *uuid.UUID      `json:"event_id"`
	Topic   string          `json:"topic"`
	Key     *uuid.UUID      `json:"key"`
	Kind    string          `json:"kind"`
	Payload json.RawMessage `json:"payload"`
	Created *time.Time      `json:"created_at"`
}

func decode(record *kgo.Record) (event, error) {
	var e event
	if record.Topic != commands || jsonv2.Unmarshal(record.Value, &e) != nil ||
		e.ID == nil || e.Key == nil || e.Created == nil || len(e.Payload) == 0 || e.Payload[0] != '{' ||
		e.Topic != commands || e.Key.String() != string(record.Key) {
		return event{}, invalidRecord
	}
	switch e.Kind {
	case "media.process", "media.copy", "media.delete":
		return e, nil
	}
	return event{}, invalidRecord
}

func accept(ctx context.Context, s *Service, e event) error {
	return s.queue().Accept(ctx, *e.ID, *e.Key, e.Kind, e.Payload)
}

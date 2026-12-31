// Package events consumes the shared v1 envelopes with Notifications' own
// database role. Inbox markers and all effects of a command commit together.
package events

import (
	"context"
	"encoding/json"
	"errors"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/twmb/franz-go/pkg/kgo"

	"simplechat/notifications/internal/core"
)

const (
	group    = "notifications.v1"
	identity = "identity.events.v1"
	commands = "notification.commands.v1"
)

var (
	invalidRecord = errors.New("invalid or misrouted v1 event")
	invalidTarget = errors.New("invalid notification target")
)

type event struct {
	ID      *uuid.UUID                 `json:"event_id"`
	Topic   string                     `json:"topic"`
	Account *uuid.UUID                 `json:"key"`
	Kind    string                     `json:"kind"`
	Payload map[string]json.RawMessage `json:"payload"`
	Created *time.Time                 `json:"created_at"`
}

func decode(record *kgo.Record) (event, error) {
	var e event
	if json.Unmarshal(record.Value, &e) != nil || e.ID == nil || e.Account == nil ||
		e.Created == nil || e.Payload == nil || e.Topic != record.Topic || e.Account.String() != string(record.Key) {
		return event{}, invalidRecord
	}
	switch e.Kind {
	case "profile.changed", "user.changed", "session.revoked":
		if e.Topic == identity {
			return e, nil
		}
	case "push.message", "push.security", "push.membership":
		if e.Topic == commands {
			return e, nil
		}
	}
	return event{}, invalidRecord
}

func (e event) id(key string) (*uuid.UUID, error) {
	var id *uuid.UUID
	if json.Unmarshal(e.Payload[key], &id) != nil || id == nil {
		return nil, invalidTarget
	}
	return id, nil
}

func (e event) number(key string) (*int64, error) {
	var n json.Number
	if json.Unmarshal(e.Payload[key], &n) != nil {
		return nil, invalidTarget
	}
	v, err := n.Int64()
	if err != nil {
		return nil, invalidTarget
	}
	return &v, nil
}

// The common batch (many message recipients, often no device) takes one
// round trip. Claim the IDs even for users with no eligible installation.
// The row locks follow the same order as token registration.
const enqueue = `
WITH input AS (
    SELECT * FROM unnest(
        $2::uuid[], $3::uuid[], $4::timestamptz[], $5::boolean[],
        $6::uuid[], $7::uuid[], $8::bigint[], $9::bigint[]
    ) AS i(id,account,created,allow_web,message,membership,seq,security)
), claimed AS (
    INSERT INTO service_inbox(consumer,event_id)
    SELECT $1,id FROM input
    ON CONFLICT DO NOTHING RETURNING event_id
)
INSERT INTO push_jobs(device_id,message_id,membership_id,membership_seq,event_id,created_at,traceparent)
SELECT d.id,i.message,i.membership,i.seq,i.security,i.created,NULLIF($10,'')
FROM input i JOIN claimed c ON c.event_id=i.id
JOIN push_devices d ON d.account_id=i.account
WHERE d.bound_at<=i.created AND i.created>now()-interval '24 hours'
  AND ((d.channel='apns' AND (i.seq IS NULL OR d.preview_version=1))
       OR (d.channel='web' AND i.allow_web AND (
           num_nonnulls(d.web_message_since,d.web_membership_since,
                        d.web_security_since,d.web_call_since)=0
           OR CASE WHEN i.message IS NOT NULL THEN d.web_message_since
                   WHEN i.seq IS NOT NULL THEN d.web_membership_since
                   ELSE d.web_security_since END <= i.created
       )))
ORDER BY d.id FOR KEY SHARE OF d
ON CONFLICT DO NOTHING
RETURNING (SELECT channel FROM push_devices WHERE id=push_jobs.device_id)`

func schedule(ctx context.Context, s *core.Service, batch []event) error {
	n := len(batch)
	ids, accounts := make([]uuid.UUID, n), make([]uuid.UUID, n)
	created, allowed := make([]time.Time, n), make([]bool, n)
	messages, memberships := make([]*uuid.UUID, n), make([]*uuid.UUID, n)
	seq, security := make([]*int64, n), make([]*int64, n)
	for i, e := range batch {
		ids[i], accounts[i], created[i] = *e.ID, *e.Account, *e.Created
		allowed[i] = s.Policy.Allows(*e.Account, e.Created)
		var err error
		switch e.Kind {
		case "push.message":
			if messages[i], err = e.id("message_id"); err == nil {
				memberships[i], err = e.id("membership_id")
			}
		case "push.membership":
			if memberships[i], err = e.id("membership_id"); err == nil {
				seq[i], err = e.number("membership_seq")
				if err == nil && *seq[i] <= 0 {
					return invalidTarget
				}
			}
		case "push.security":
			security[i], err = e.number("security_event_id")
		default:
			return invalidTarget
		}
		if err != nil {
			return err
		}
	}
	rows, err := s.DB.Query(ctx, enqueue, group, ids, accounts, created, allowed, messages, memberships, seq, security, parent(ctx))
	if err != nil {
		return err
	}
	// Reading through ReadyForQuery includes the implicit transaction's
	// COMMIT result. A failed statement or a duplicate must never signal.
	queued := make(map[string]bool)
	var channel string
	_, err = pgx.ForEachRow(rows, []any{&channel}, func() error {
		queued[channel] = true
		return nil
	})
	if err != nil {
		return err
	}
	for channel := range queued {
		s.Wake(channel)
	}
	return nil
}

func accept(ctx context.Context, s *core.Service, e event) error {
	if e.Topic == commands {
		return schedule(ctx, s, []event{e})
	}
	return pgx.BeginFunc(ctx, s.DB, func(tx pgx.Tx) error {
		tag, err := tx.Exec(ctx, `INSERT INTO service_inbox(consumer,event_id) VALUES ($1,$2) ON CONFLICT DO NOTHING`, group, *e.ID)
		if err != nil || tag.RowsAffected() == 0 || e.Kind != "session.revoked" {
			return err
		}
		sid, err := e.id("session_id")
		if err != nil {
			return err
		}
		if err = core.Lock(ctx, tx, *sid); err != nil {
			return err
		}
		_, err = tx.Exec(ctx, `
        WITH removed_push AS (DELETE FROM push_devices WHERE session_id=$1 AND account_id=$2),
             removed_voip AS (DELETE FROM voip_devices WHERE session_id=$1 AND account_id=$2),
             removed_state AS (DELETE FROM web_push_state WHERE session_id=$1)
        DELETE FROM call_activities WHERE session_id=$1`, *sid, *e.Account)
		return err
	})
}

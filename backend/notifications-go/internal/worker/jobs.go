// Package worker delivers durable alerts. A lease belongs to one attempt,
// never to the process or to a provider connection.
package worker

import (
	"context"
	"encoding/hex"
	"encoding/json"
	"errors"
	"math/rand/v2"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"

	"simplechat/notifications/internal/core"
	"simplechat/notifications/internal/push"
)

const maxAttempts = 5

type lease struct {
	job, id, device uuid.UUID
	channel, parent string
	attempt         int
}

// Lock only the selected job, not the device. Commit before the first RPC.
const take = `
WITH due AS (
 SELECT j.id,j.available_at FROM push_jobs j JOIN push_devices d ON d.id=j.device_id
 WHERE d.channel=$1 AND j.failed_at IS NULL AND j.available_at<=now()
 ORDER BY j.available_at,j.id FOR UPDATE OF j SKIP LOCKED LIMIT 1
)
UPDATE push_jobs j SET
 lease=CASE WHEN attempts<$2 THEN gen_random_uuid() END,
 available_at=CASE WHEN attempts<$2 THEN now()+interval '60 seconds' ELSE j.available_at END,
 failed_at=CASE WHEN attempts>=$2 THEN now() END,
 last_error=CASE WHEN attempts>=$2 THEN 'lease_expired' ELSE last_error END,
 attempts=CASE WHEN attempts<$2 THEN attempts+1 ELSE attempts END
FROM due WHERE j.id=due.id
RETURNING j.id,j.lease,j.device_id,j.attempts,coalesce(j.traceparent,''),extract(epoch from now()-due.available_at)::float8`

func claim(ctx context.Context, s *core.Service, channel string) (*lease, error) {
	for {
		l := lease{channel: channel}
		var age float64
		var id *uuid.UUID
		err := s.DB.QueryRow(ctx, take, channel, maxAttempts).Scan(&l.job, &id, &l.device, &l.attempt, &l.parent, &age)
		if errors.Is(err, pgx.ErrNoRows) {
			check(ctx, channel, "empty")
			return nil, nil
		}
		if err != nil {
			return nil, err
		}
		if id == nil {
			check(ctx, channel, "exhausted")
			continue
		}
		check(ctx, channel, "claimed")
		waitTime.Record(ctx, max(age, 0), labels("queue", channel))
		l.id = *id
		return &l, nil
	}
}

type candidate struct {
	account, sid, message, membership uuid.UUID
	event, seq                        int64
	created, registered               time.Time
	version                           int
	preview, encrypted                []byte
	mode, keyID, revision             string
}

const readCurrent = `
SELECT d.account_id,d.session_id,coalesce(j.message_id,'00000000-0000-0000-0000-000000000000'),
 coalesce(j.membership_id,'00000000-0000-0000-0000-000000000000'),
 coalesce(j.event_id,0),coalesce(j.membership_seq,0),j.created_at,d.registered_at,
 coalesce(d.preview_version,0),d.preview_public_key,d.ciphertext,
 coalesce(d.web_mode,''),coalesce(d.web_key_id,''),coalesce(w.revision,'')
FROM push_jobs j JOIN push_devices d ON j.device_id=d.id
LEFT JOIN web_push_state w ON w.session_id=d.session_id
WHERE j.id=$1 AND j.lease=$2 AND j.device_id=$3 AND d.channel=$4 AND j.available_at>now()
 AND j.created_at>now()-interval '24 hours'
 AND (d.channel='apns' OR num_nonnulls(d.web_message_since,d.web_membership_since,
   d.web_security_since,d.web_call_since)=0 OR
   CASE WHEN j.message_id IS NOT NULL THEN d.web_message_since
        WHEN j.membership_seq IS NOT NULL THEN d.web_membership_since
        ELSE d.web_security_since END<=j.created_at)`

func (l lease) read(ctx context.Context, s *core.Service) (*candidate, error) {
	var c candidate
	err := s.DB.QueryRow(ctx, readCurrent, l.job, l.id, l.device, l.channel).Scan(
		&c.account, &c.sid, &c.message, &c.membership, &c.event, &c.seq, &c.created, &c.registered,
		&c.version, &c.preview, &c.encrypted, &c.mode, &c.keyID, &c.revision)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	return &c, nil
}

type destination struct {
	*candidate
	payload push.Payload
}

var (
	errAccess  = errors.New("access_unavailable")
	errChanged = errors.New("settings_changed")
	errPayload = errors.New("invalid_payload")
)

// A null projection means that the recipient no longer has access. Never
// reconstruct a message, title or security preview from a queued command.
func (l lease) destination(ctx context.Context, s *core.Service) (*destination, error) {
	before, err := l.read(ctx, s)
	if err != nil || before == nil {
		return nil, err
	}
	client, detailed := "ios", len(before.preview) > 0
	if l.channel == "web" {
		if before.revision == "" || !s.Policy.Allows(before.account, &before.created) {
			return nil, nil
		}
		client, detailed = "web", before.mode == "full"
	}
	body := map[string]any{"account_id": before.account, "detailed": detailed}
	var kind string
	if before.event > 0 {
		kind = "security"
		body["session_id"], body["event_id"], body["client"] = before.sid, before.event, client
	} else {
		allowed, err := s.Allowed(ctx, before.account, before.sid, client, nil)
		if err != nil {
			return nil, errAccess
		}
		if !allowed || before.membership == uuid.Nil {
			return nil, nil
		}
		body["membership_id"] = before.membership
		switch {
		case before.message != uuid.Nil:
			kind = "message"
			body["message_id"] = before.message
		case before.seq > 0 && (client == "web" || before.version == 1):
			kind = "membership"
			body["membership_seq"] = before.seq
		default:
			return nil, nil
		}
	}
	var alert json.RawMessage
	if err := s.RPC.Post(ctx, "/internal/push/"+kind, body, &alert); err != nil {
		return nil, errAccess
	}
	if string(alert) == "null" {
		return nil, nil
	}

	// No connection remains checked out during the preceding HTTP calls.
	current, err := l.read(ctx, s)
	if err != nil || current == nil {
		return nil, err
	}
	if current.account != before.account || current.sid != before.sid {
		return nil, nil
	}
	if client == "web" {
		if current.revision == "" || current.keyID == "" {
			return nil, nil
		}
		if current.revision != before.revision || current.mode != before.mode {
			return nil, errChanged
		}
	} else {
		if current.seq > 0 && current.version != 1 {
			return nil, nil
		}
		current.revision = ""
	}
	payload, err := push.BuildPayload(kind, alert, current.membership, current.event, l.job, l.device, current.revision, detailed, current.preview, current.account)
	if err != nil {
		return nil, errPayload
	}
	return &destination{current, payload}, nil
}

type appleSender interface {
	Send(context.Context, uuid.UUID, string, push.Payload) push.Outcome
}
type webSender interface {
	Send(context.Context, push.Subscription, string, push.Payload, int) push.Outcome
}
type delivery struct {
	*core.Service
	apple appleSender
	web   webSender
}

func (d delivery) send(ctx context.Context, l lease, row *destination) push.Outcome {
	expires := row.created.Add(24 * time.Hour)
	ttl := min(300, int(time.Until(expires).Seconds()))
	if ttl <= 0 {
		return push.Outcome{Error: "expired"}
	}
	bad := push.Outcome{Error: "invalid_ciphertext"}
	if l.channel == "web" {
		sub, err := d.Subscription(l.device, row.encrypted)
		if err != nil {
			return bad
		}
		call, cancel := context.WithTimeout(ctx, 15*time.Second)
		defer cancel()
		return d.web.Send(call, sub, row.keyID, row.payload, ttl)
	}
	token, err := d.Open(row.encrypted, l.device[:])
	if err != nil {
		return bad
	}
	call, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	return d.apple.Send(call, l.job, hex.EncodeToString(token), row.payload)
}

const owned = "id=$1 AND lease=$2 AND available_at>clock_timestamp()"

func retryDelay(out push.Outcome, attempt int) time.Duration {
	if !out.Retry || attempt >= maxAttempts {
		return 0
	}
	delay := time.Duration(out.MinimumDelay+10<<(attempt-1)) * time.Second
	return delay + rand.N(delay/10)
}

func (l lease) finish(ctx context.Context, s *core.Service, out push.Outcome, row *destination) (string, error) {
	if out.Invalid && row != nil {
		err := pgx.BeginFunc(ctx, s.DB, func(tx pgx.Tx) error {
			if l.channel == "web" {
				if err := core.Lock(ctx, tx, row.sid); err != nil {
					return err
				}
			}
			// Lock in registration order (device, then job). A provider reply
			// can wait behind a registration while another worker takes over.
			// Check the deadline only after both locks have been acquired.
			if _, err := tx.Exec(ctx, "SELECT id FROM push_devices WHERE id=$1 FOR UPDATE", l.device); err != nil {
				return err
			}
			locked, err := tx.Exec(ctx, "SELECT id FROM push_jobs WHERE id=$1 AND lease=$2 AND device_id=$3 FOR UPDATE", l.job, l.id, l.device)
			if err != nil || locked.RowsAffected() == 0 {
				return err
			}
			deleted, err := tx.Exec(ctx, `DELETE FROM push_devices WHERE id=$3 AND registered_at=$4 AND channel=$5
    AND session_id=$6 AND EXISTS(SELECT 1 FROM push_jobs WHERE `+owned+`)
    AND (channel='apns' OR EXISTS(SELECT 1 FROM web_push_state WHERE session_id=$6 AND revision=$7))`,
				l.job, l.id, l.device, row.registered, l.channel, row.sid, row.revision)
			if err != nil {
				return err
			}
			if deleted.RowsAffected() == 0 {
				_, err = tx.Exec(ctx, "DELETE FROM push_jobs WHERE "+owned, l.job, l.id)
			} else if l.channel == "web" {
				_, err = tx.Exec(ctx, "UPDATE web_push_state SET revision=gen_random_uuid()::text WHERE session_id=$1", row.sid)
			}
			return err
		})
		return "invalid", err
	}
	if out.Error == "" {
		_, err := s.DB.Exec(ctx, "DELETE FROM push_jobs WHERE "+owned, l.job, l.id)
		if row == nil {
			return "cancelled", err
		}
		return "accepted", err
	}
	now := time.Now()
	delay := retryDelay(out, l.attempt)
	if row != nil && !now.Add(delay).Before(row.created.Add(24*time.Hour)) {
		delay = 0
	}
	var failed *time.Time
	result := "retry"
	if delay == 0 {
		failed = &now
		result = "failed"
		if out.Error == "web_authorization" {
			result = "auth_error"
		}
	}
	_, err := s.DB.Exec(ctx, "UPDATE push_jobs SET lease=NULL,last_error=$3,available_at=$4,failed_at=$5 WHERE "+owned, l.job, l.id, out.Error, now.Add(delay), failed)
	return result, err
}

func (d delivery) attempt(ctx context.Context, l lease) (string, error) {
	row, err := l.destination(ctx, d.Service)
	if errors.Is(err, errChanged) {
		row, err = l.destination(ctx, d.Service)
	}
	var out push.Outcome
	switch err {
	case nil:
		if row != nil {
			out = d.send(ctx, l, row)
		}
	case errChanged, errAccess, errPayload:
		out = push.Outcome{Error: err.Error(), Retry: err != errPayload}
	default:
		return "error", err
	}
	return l.finish(ctx, d.Service, out, row)
}

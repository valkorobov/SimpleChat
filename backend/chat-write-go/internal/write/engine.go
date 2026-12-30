package write

import (
	"context"
	"errors"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/trace"

	"simplechat/chat-read/shared"
)

type Engine struct {
	Pool    *pgxpool.Pool
	Refresh func(context.Context, []string) error
	Probe   *Probe
}

// WithOutbox propagates the request trace to direct inserts and triggers.
// Refreshing the profile projection can emit user.changed in a separate
// transaction before the message itself is written.
func WithOutbox(ctx context.Context, pool *pgxpool.Pool, fn func(pgx.Tx) error) error {
	return pgx.BeginFunc(ctx, pool, func(tx pgx.Tx) error {
		if trace.SpanContextFromContext(ctx).IsValid() {
			headers := propagation.MapCarrier{}
			propagation.TraceContext{}.Inject(ctx, headers)
			if _, err := tx.Exec(ctx, "SELECT set_config('simplechat.traceparent',$1,true)", headers.Get("traceparent")); err != nil {
				return err
			}
		}
		return fn(tx)
	})
}

type access struct {
	role           string
	group, blocked bool
}

type result struct {
	status int
	body   any
}

// Each request owns its command and transaction state. For requests with
// mentions a short preflight transaction precedes the directory RPC.
type operation struct {
	Command
	ctx    context.Context
	tx     pgx.Tx
	access access
	digest []byte
	result result
	probe  *Probe
}

func (e Engine) Execute(ctx context.Context, c Command) (int, any, error) {
	if c.Mentions == nil {
		c.Mentions = []Mention{}
	}
	o := operation{Command: c, ctx: ctx, probe: e.Probe}
	switch c.Op {
	case "send":
		digest, err := o.prepare()
		if err != nil {
			return 0, nil, err
		}
		o.digest = digest
	case "edit", "delete":
	case "react", "unreact":
		if !validEmoji(c.Emoji) {
			return 0, nil, shared.Fail(422, "invalid_emoji")
		}
	default:
		return 0, nil, shared.Fail(422, "invalid_request")
	}
	if len(c.Mentions) > 0 || c.Kind == "forward" {
		var members []string
		err := pgx.BeginFunc(ctx, e.Pool, func(tx pgx.Tx) error {
			o.tx = tx
			if c.Kind == "forward" {
				return o.forwardReceipt()
			}
			var err error
			members, err = o.mentionParticipants()
			return err
		})
		if err != nil {
			return 0, nil, err
		}
		if o.result.status != 0 {
			return o.result.status, o.result.body, nil
		}
		if len(members) > 0 {
			if e.Refresh == nil {
				return 0, nil, shared.Fail(503, "service_unavailable")
			}
			if err := e.Refresh(ctx, members); err != nil {
				return 0, nil, err
			}
		}
	}
	err := WithOutbox(ctx, e.Pool, func(tx pgx.Tx) error {
		o.tx = tx
		if o.Op == "send" {
			return o.send()
		}
		return o.mutate()
	})
	if errors.Is(err, errCollision) {
		// A legacy writer may bypass the client-key lock. The transaction
		// above has already rolled back the sequence advance and media bind.
		err = pgx.BeginFunc(ctx, e.Pool, func(tx pgx.Tx) error {
			o.tx = tx
			if err := o.lockChats(false); err != nil {
				return err
			}
			ok, err := o.receipt()
			if err == nil && !ok {
				return shared.Fail(409, "idempotency_conflict")
			}
			return err
		})
	}
	if err != nil {
		return 0, nil, err
	}
	return o.result.status, o.result.body, nil
}

// Lock direct pairs before chat rows. For a forward the ordering must match
// Python in both directions. Each access check then gets a fresh snapshot,
// including membership changes committed while we waited on the lock.
func (o *operation) lockChats(both bool) error {
	b := &pgx.Batch{}
	if both {
		b.Queue(`SELECT pg_advisory_xact_lock(hashtextextended(first_account_id::text || ':' || second_account_id::text,0))
			FROM (SELECT first_account_id,second_account_id FROM direct_chats WHERE chat_id IN ($1,$2)
			ORDER BY first_account_id,second_account_id) pairs`, o.ChatID, o.SourceChatID)
		b.Queue("SELECT id FROM chats WHERE id IN ($1,$2) ORDER BY id FOR UPDATE", o.ChatID, o.SourceChatID)
	} else {
		b.Queue(`SELECT pg_advisory_xact_lock(hashtextextended(first_account_id::text || ':' || second_account_id::text,0))
			FROM direct_chats WHERE chat_id=$1`, o.ChatID)
		b.Queue("SELECT id FROM chats WHERE id=$1 FOR UPDATE", o.ChatID)
	}
	if err := o.tx.SendBatch(o.stage("lock_chats"), b).Close(); err != nil {
		return err
	}
	mid, role, group, blocked, err := shared.Access(o.stage("access"), o.tx, o.Actor, o.ChatID)
	if err != nil {
		return err
	}
	if mid != o.MembershipID {
		return shared.Fail(409, "stale_membership")
	}
	o.access = access{role, group, blocked}
	return nil
}

func (o *operation) view(status int) error {
	if o.probe != nil {
		start := time.Now()
		defer func() {
			us := time.Since(start).Microseconds()
			o.probe.view.Add(us)
			if values := Timings(o.ctx); values != nil {
				values["view"] += us
			}
		}()
	}
	message, err := shared.MessageWithAccess(o.ctx, o.tx, o.Actor, o.ChatID, o.MessageID, o.access.role, o.access.group, o.access.blocked)
	if err != nil {
		return err
	}
	if status == 409 {
		message = map[string]any{"code": "version_conflict", "current": message}
	}
	o.result = result{status, message}
	return nil
}

func (o *operation) advance(reveal bool) (int64, error) {
	const advance = "UPDATE chats SET last_event_seq=last_event_seq+1 WHERE id=$1 RETURNING last_event_seq"
	query := advance
	if reveal {
		query = `WITH reveal AS (UPDATE memberships SET hidden=false WHERE chat_id=$1 AND hidden) ` + advance
	}
	var seq int64
	err := o.tx.QueryRow(o.stage("advance"), query, o.ChatID).Scan(&seq)
	return seq, err
}

func (o *operation) changed(seq int64, event string, status int) error {
	// NOTIFY becomes visible at COMMIT. The durable queue, not the signal,
	// is authoritative if the publisher or listener is down.
	_, err := o.tx.Exec(o.stage("journal"), `
		WITH journal AS (
			INSERT INTO chat_events(chat_id,seq,kind,entity_id) VALUES ($1,$2,$3::text,$4)
		), hint AS (
			INSERT INTO service_outbox(topic,key,kind,payload)
			VALUES ('chat.events.v1',$1,'chat.changed',
				jsonb_build_object('seq',$2::bigint,'kind',$3::text,'entity_id',$4::uuid))
		)
		SELECT pg_notify('chat_write_outbox','')`, o.ChatID, seq, event, o.MessageID)
	if err != nil {
		return err
	}
	return o.view(status)
}

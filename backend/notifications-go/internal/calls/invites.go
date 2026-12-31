// Package calls delivers short-lived, re-authorized hints. No ringing or
// ActivityKit message enters the durable notification queue.
package calls

import (
	"bytes"
	"context"
	"encoding/hex"
	"errors"
	"net/http"
	"os"
	"sync"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/metric"

	"simplechat/notifications/internal/core"
	"simplechat/notifications/internal/push"
)

var (
	meter      = otel.Meter("simplechat")
	calls, _   = meter.Int64Counter("simplechat.calls")
	invites, _ = meter.Int64Counter("simplechat.call.web.invites")
	latency, _ = meter.Float64Histogram("simplechat.call.web.acceptance", metric.WithUnit("s"),
		metric.WithExplicitBucketBoundaries(.5, 1, 1.5, 2, 2.5, 3, 5, 10, 15, 30))
)

func count(ctx context.Context, result string) {
	invites.Add(ctx, 1, metric.WithAttributes(attribute.String("result", result)))
}
func event(ctx context.Context, name string) {
	calls.Add(ctx, 1, metric.WithAttributes(attribute.String("event", name)))
}

type apple interface {
	Send(context.Context, uuid.UUID, string, push.Payload) push.Outcome
	SendAdmission(context.Context, uuid.UUID, string, int64, bool) push.Outcome
}
type browser interface {
	Send(context.Context, push.Subscription, string, push.Payload, int) push.Outcome
}

type server struct {
	*core.Service
	ctx                         context.Context
	pending                     sync.WaitGroup
	rings, activities, slots    chan struct{}
	apns                        apple
	web                         browser
	enabledWeb, enabledActivity bool
}

// Call the returned function after stopping HTTP and cancelling ctx.
func Register(ctx context.Context, mux *http.ServeMux, s *core.Service) func() {
	h := &server{Service: s, ctx: ctx, rings: make(chan struct{}, 8), activities: make(chan struct{}, 8), slots: make(chan struct{}, 8),
		enabledWeb:      s.Web != nil && os.Getenv("SIMPLECHAT_WEB_CALL_PUSH") == "1",
		enabledActivity: s.APNS != nil && os.Getenv("SIMPLECHAT_CALL_ACTIVITIES") == "1"}
	if s.APNS != nil {
		h.apns = s.APNS
	}
	if s.Web != nil {
		h.web = s.Web
	}
	h.routes(mux)
	return h.pending.Wait
}
func (h *server) routes(mux *http.ServeMux) {
	core.Handle(mux, "POST /internal/web-push/ring", h.ring)
	core.Handle(mux, "POST /internal/calls/group-invite", h.invite)
	core.Handle(mux, "POST /internal/calls/activity-changed", h.changed)
	core.Handle(mux, "PUT /v1/notifications/call-activities/{binding_id}", h.activity)
	core.Handle(mux, "DELETE /v1/notifications/call-activities/{binding_id}", h.activity)
}
func (h *server) start(pool chan struct{}, timeout time.Duration, run func(context.Context)) bool {
	select {
	case pool <- struct{}{}:
		h.pending.Go(func() {
			defer func() { <-pool }()
			ctx, cancel := context.WithTimeout(h.ctx, timeout)
			defer cancel()
			run(ctx)
		})
		return true
	default:
		return false
	}
}

type invitation struct {
	Account uuid.UUID `json:"account_id"`
	Call    uuid.UUID `json:"call_id"`
	Started time.Time `json:"started_at"`
	Expires time.Time `json:"expires_at"`
	Media   string    `json:"requested_media"`
}

func (h *server) ring(w http.ResponseWriter, r *http.Request) *core.Error {
	var req invitation
	if core.Decode(r, &req) != nil || req.Account == uuid.Nil || req.Call == uuid.Nil || req.Started.IsZero() || req.Expires.IsZero() || req.Media != "audio" && req.Media != "video" {
		return core.Invalid()
	}
	left := time.Until(req.Expires)
	switch {
	case !h.enabledWeb || !h.Policy.Allows(req.Account, &req.Started):
		count(r.Context(), "disabled")
	case left < time.Second || !req.Started.Before(req.Expires):
		count(r.Context(), "expired")
	case !h.start(h.rings, min(10*time.Second, left), func(ctx context.Context) { h.deliver(ctx, req) }):
		count(r.Context(), "busy")
		return core.Unavailable()
	}
	core.Write(w, 204, nil)
	return nil
}

type device struct{ ID, SID uuid.UUID }

const eligible = `d.channel='web' AND d.account_id=$1 AND d.bound_at<=$2 AND d.web_call_since<=$2`

func (h *server) deliver(ctx context.Context, req invitation) {
	var cursor *uuid.UUID
	for time.Until(req.Expires) >= time.Second && ctx.Err() == nil {
		rows, err := h.DB.Query(ctx, `SELECT d.id,d.session_id FROM push_devices d WHERE `+eligible+`
   AND ($3::uuid IS NULL OR d.id>$3) ORDER BY d.id LIMIT 4`, req.Account, req.Started, cursor)
		if err != nil {
			count(ctx, "error")
			return
		}
		batch, err := pgx.CollectRows(rows, pgx.RowToStructByPos[device])
		if err != nil {
			count(ctx, "error")
			return
		}
		var wg sync.WaitGroup
		for _, d := range batch {
			wg.Go(func() { count(ctx, h.send(ctx, req, d)) })
		}
		wg.Wait()
		if len(batch) < 4 {
			return
		}
		cursor = &batch[len(batch)-1].ID
	}
	if ctx.Err() != nil {
		count(ctx, "timeout")
	}
}

type binding struct {
	revision, mode, key string
	sealed              []byte
}

func (h *server) binding(ctx context.Context, req invitation, d device) (binding, error) {
	var b binding
	err := h.DB.QueryRow(ctx, `SELECT w.revision,d.web_mode,d.web_key_id,d.ciphertext FROM push_devices d
  JOIN web_push_state w USING(session_id) WHERE `+eligible+` AND d.id=$3 AND d.session_id=$4`, req.Account, req.Started, d.ID, d.SID).Scan(&b.revision, &b.mode, &b.key, &b.sealed)
	return b, err
}

type permit struct {
	Job     uuid.UUID `json:"job_id"`
	Retry   uuid.UUID `json:"retry_token"`
	Caller  *string   `json:"caller_name"`
	Expires time.Time `json:"expires_at"`
	Media   string    `json:"requested_media"`
}

func (h *server) send(ctx context.Context, req invitation, d device) string {
	var retry *uuid.UUID
	for attempt := 0; attempt < 2; attempt++ {
		if time.Until(req.Expires) < time.Second {
			return "expired"
		}
		allowed, err := h.Allowed(ctx, req.Account, d.SID, "web", nil)
		if err != nil {
			return "error"
		}
		if !allowed {
			return "revoked"
		}
		before, err := h.binding(ctx, req, d)
		if errors.Is(err, pgx.ErrNoRows) {
			return "disabled"
		}
		if err != nil {
			return "error"
		}
		detailed := before.mode == "full"
		var p *permit
		err = h.RPC.Post(ctx, "/internal/calls/web-push-claim", map[string]any{
			"account_id": req.Account, "call_id": req.Call, "session_id": d.SID, "binding_id": d.ID, "detailed": detailed, "retry_token": retry,
		}, &p)
		if err != nil {
			return "error"
		}
		if p == nil {
			return "suppressed"
		}
		if p.Job == uuid.Nil || p.Retry == uuid.Nil || p.Expires.IsZero() || p.Media != "audio" && p.Media != "video" {
			return "error"
		}
		b, err := h.binding(ctx, req, d)
		if errors.Is(err, pgx.ErrNoRows) {
			return "changed"
		}
		if err != nil {
			return "error"
		}
		if b.revision != before.revision || b.mode != before.mode {
			return "changed"
		}
		sub, err := h.Subscription(d.ID, b.sealed)
		if err != nil {
			return "error"
		}
		end := req.Expires
		if p.Expires.Before(end) {
			end = p.Expires
		}
		ttl := min(15, int(time.Until(end).Seconds()))
		if ttl < 1 {
			return "expired"
		}
		payload := push.Payload{"v": 1, "kind": "incoming_call", "job_id": p.Job, "call_id": req.Call, "binding_id": d.ID,
			"revision": b.revision, "expires_at": end.UTC().Format("2006-01-02T15:04:05.000000-07:00"), "requested_media": p.Media}
		if detailed && p.Caller != nil && *p.Caller != "" {
			for k, v := range push.CallDisplay(*p.Caller, p.Media == "video") {
				payload[k] = v
			}
		}
		call, cancel := context.WithTimeout(ctx, min(3*time.Second, time.Until(end)))
		out := h.web.Send(call, sub, b.key, payload, ttl)
		expired := call.Err() != nil
		cancel()
		switch {
		case expired:
			return "timeout"
		case out.Error == "":
			latency.Record(ctx, max(0, time.Since(req.Started).Seconds()))
			return "accepted"
		case out.Invalid:
			if err := h.invalidate(ctx, d, b.revision); err != nil {
				return "error"
			}
			return "expired_subscription"
		case out.Error == "web_authorization":
			return "auth_error"
		}
		delay := max(250*time.Millisecond, time.Duration(out.MinimumDelay)*time.Second)
		if attempt > 0 || !out.Retry || out.Error == "web_transport" || delay > 2*time.Second || time.Until(end) <= delay+time.Second {
			return "failed"
		}
		retry = &p.Retry
		select {
		case <-ctx.Done():
			return "timeout"
		case <-time.After(delay):
		}
	}
	return "failed"
}

func (h *server) invalidate(ctx context.Context, d device, revision string) error {
	return pgx.BeginFunc(ctx, h.DB, func(tx pgx.Tx) error {
		if err := core.Lock(ctx, tx, d.SID); err != nil {
			return err
		}
		_, err := tx.Exec(ctx, `WITH removed AS (
   DELETE FROM push_devices d USING web_push_state w WHERE d.channel='web' AND d.id=$1 AND
   d.session_id=$2 AND w.session_id=d.session_id AND w.revision=$3 RETURNING d.session_id)
   UPDATE web_push_state SET revision=gen_random_uuid()::text WHERE session_id IN (SELECT session_id FROM removed)`, d.ID, d.SID, revision)
		return err
	})
}

type groupInvite struct {
	Room    uuid.UUID  `json:"room_id"`
	Account uuid.UUID  `json:"account_id"`
	Sender  uuid.UUID  `json:"sender"`
	Member  *uuid.UUID `json:"membership_id"`
	Job     uuid.UUID  `json:"job_id"`
}

func (h *server) invite(w http.ResponseWriter, r *http.Request) *core.Error {
	// A link invitation must explicitly send null. Omission leaves a zero UUID.
	req := groupInvite{Member: new(uuid.UUID)}
	if core.Decode(r, &req) != nil || req.Room == uuid.Nil || req.Account == uuid.Nil ||
		req.Sender == uuid.Nil || req.Job == uuid.Nil || req.Member != nil && *req.Member == uuid.Nil {
		return core.Invalid()
	}
	if (h.apns != nil || h.web != nil) && !h.start(h.rings, 12*time.Second, func(ctx context.Context) {
		if err := h.group(ctx, req); err != nil {
			h.Monitor.Failure(ctx, "calls.group_push")
		}
	}) {
		return core.Unavailable()
	}
	core.Write(w, 204, nil)
	return nil
}

type recipient struct {
	id, sid                uuid.UUID
	channel, revision, key string
	sealed                 []byte
}

func (h *server) group(ctx context.Context, req groupInvite) error {
	now := time.Now()
	const query = `SELECT d.id,d.session_id,d.channel,coalesce(w.revision,''),coalesce(d.web_key_id,''),d.ciphertext
 FROM push_devices d LEFT JOIN web_push_state w USING(session_id)
 WHERE d.account_id=$1 AND d.bound_at<=$2 AND (d.channel='apns' OR d.web_message_since<=$2)`
	var cursor *uuid.UUID
	for {
		rows, err := h.DB.Query(ctx, query+" AND ($3::uuid IS NULL OR d.id>$3) ORDER BY d.id LIMIT 16", req.Account, now, cursor)
		if err != nil {
			return err
		}
		targets, err := pgx.CollectRows(rows, func(row pgx.CollectableRow) (recipient, error) {
			var d recipient
			err := row.Scan(&d.id, &d.sid, &d.channel, &d.revision, &d.key, &d.sealed)
			return d, err
		})
		if err != nil {
			return err
		}
		for _, d := range targets {
			client := "ios"
			if d.channel == "web" {
				if h.web == nil || !h.Policy.Allows(req.Account, &now) || d.key == "" || d.revision == "" {
					continue
				}
				client = "web"
			} else if h.apns == nil {
				continue
			}
			allowed, err := h.Allowed(ctx, req.Account, d.sid, client, nil)
			if err != nil {
				return err
			}
			if !allowed {
				continue
			}
			var ok bool
			if err := h.RPC.Post(ctx, "/internal/calls/group-verify", req, &ok); err != nil || !ok {
				return err
			}
			var rev string
			var sealed []byte
			err = h.DB.QueryRow(ctx, `SELECT coalesce(w.revision,''), d.ciphertext FROM push_devices d
    LEFT JOIN web_push_state w USING(session_id) WHERE d.account_id=$1 AND d.id=$2 AND d.session_id=$3 AND d.bound_at<=$4
    AND (d.channel='apns' OR d.web_message_since<=$4)`, req.Account, d.id, d.sid, now).Scan(&rev, &sealed)
			if errors.Is(err, pgx.ErrNoRows) {
				continue
			}
			if err != nil {
				return err
			}
			if rev != d.revision || !bytes.Equal(d.sealed, sealed) {
				continue
			}
			payload := push.Payload{"kind": "room", "room_id": req.Room}
			var out push.Outcome
			if d.channel == "web" {
				sub, err := h.Subscription(d.id, d.sealed)
				if err != nil {
					return err
				}
				payload["v"], payload["job_id"], payload["binding_id"], payload["revision"] = 1, req.Job, d.id, rev
				out = h.web.Send(ctx, sub, d.key, payload, 30)
			} else {
				token, err := h.Open(d.sealed, d.id[:])
				if err != nil {
					return err
				}
				payload["aps"] = map[string]any{"alert": map[string]string{"title": "SimpleChat", "body": "Приглашение в групповой звонок"}}
				out = h.apns.Send(ctx, uuid.New(), hex.EncodeToString(token), payload)
			}
			if out.Error != "" {
				event(ctx, "group_push_error")
			} else {
				event(ctx, "group_push")
			}
		}
		if len(targets) < 16 {
			return nil
		}
		cursor = &targets[len(targets)-1].id
	}
}

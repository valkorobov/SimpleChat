package registration

import (
	"context"
	"encoding/json/jsontext"
	"encoding/json/v2"
	"errors"
	"net/http"
	"regexp"
	"time"
	"unicode/utf8"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"

	"simplechat/notifications/internal/core"
	"simplechat/notifications/internal/push"
)

type events struct {
	Message    bool `json:"message"`
	Membership bool `json:"membership"`
	Security   bool `json:"security"`
	Call       bool `json:"incoming_call"`
}

type boundaries struct {
	Message, Membership, Security, Call *time.Time
}

func (b boundaries) events() events {
	if b == (boundaries{}) {
		// Legacy registrations opted into ordinary alerts as of bound_at.
		return events{Message: true, Membership: true, Security: true}
	}
	return events{b.Message != nil, b.Membership != nil, b.Security != nil, b.Call != nil}
}

func (b boundaries) change(next events, bound, now time.Time) boundaries {
	before := b.events()
	since := func(enable, old bool, start *time.Time) *time.Time {
		if !enable {
			return nil
		}
		if old && !bound.IsZero() {
			if start != nil {
				return start
			}
			return &bound
		}
		return &now
	}
	return boundaries{
		since(next.Message, before.Message, b.Message),
		since(next.Membership, before.Membership, b.Membership),
		since(next.Security, before.Security, b.Security),
		since(next.Call, before.Call, b.Call),
	}
}

type webBinding struct {
	ID     uuid.UUID `json:"binding_id"`
	KeyID  string    `json:"key_id"`
	Mode   string    `json:"mode"`
	Events events    `json:"events"`
}

type status struct {
	Available             bool              `json:"available"`
	Revision              string            `json:"revision"`
	VAPID                 map[string]string `json:"vapid"`
	Binding               *webBinding       `json:"binding"`
	SupportsEvents        bool              `json:"supports_events"`
	IncomingCallAvailable bool              `json:"incoming_call_available"`
}

func (h handler) status(actor core.Actor, revision string, binding *webBinding) status {
	result := status{Revision: revision, Binding: binding, SupportsEvents: true}
	if h.Policy.Allows(actor.Account, nil) {
		result.Available = true
		result.VAPID = map[string]string{"key_id": h.Policy.KeyID, "public_key": h.Policy.PublicKey}
		result.IncomingCallAvailable = h.Calls(actor.Account)
	}
	return result
}

func (h handler) webStatus(w http.ResponseWriter, r *http.Request) *core.Error {
	actor, failure := h.Auth(r)
	if failure != nil {
		return failure
	}
	if actor.Client != "web" {
		return forbidden()
	}
	// Read the revision and the public binding in the same snapshot. The
	// encrypted address and subscription keys stay out of the status query.
	var revision string
	var id *uuid.UUID
	var key, mode *string
	var b boundaries
	err := h.DB.QueryRow(r.Context(), `SELECT s.revision, d.id, d.web_key_id, d.web_mode,
        d.web_message_since,d.web_membership_since,d.web_security_since,d.web_call_since
        FROM web_push_state s LEFT JOIN push_devices d
        ON d.session_id=s.session_id AND d.account_id=$2 AND d.channel='web'
        WHERE s.session_id=$1`, actor.Session, actor.Account).
		Scan(&revision, &id, &key, &mode, &b.Message, &b.Membership, &b.Security, &b.Call)
	var binding *webBinding
	switch {
	case errors.Is(err, pgx.ErrNoRows):
		revision = "initial"
	case err != nil:
		return core.Unavailable()
	case id != nil:
		binding = &webBinding{*id, *key, *mode, b.events()}
	}
	core.Write(w, 200, h.status(actor, revision, binding))
	return nil
}

type webRegistration struct {
	Subscription struct {
		Endpoint string `json:"endpoint"`
		Keys     struct {
			P256dh string `json:"p256dh"`
			Auth   string `json:"auth"`
		} `json:"keys"`
	} `json:"subscription"`
	KeyID  string         `json:"key_id"`
	Mode   string         `json:"mode"`
	Events jsontext.Value `json:"events"`
}

type settings struct {
	subscription push.Subscription
	keyID, mode  string
	events       *events
}

var keyID = regexp.MustCompile(`^[a-zA-Z0-9_-]{1,64}$`)

func (b webRegistration) settings() *settings {
	s := &settings{
		subscription: push.Subscription{
			Endpoint: b.Subscription.Endpoint, P256dh: b.Subscription.Keys.P256dh, Auth: b.Subscription.Keys.Auth,
		},
		keyID: b.KeyID, mode: b.Mode,
	}
	if !keyID.MatchString(s.keyID) || (s.mode != "full" && s.mode != "hidden") || s.subscription.Validate() != nil {
		return nil
	}
	if b.Events != nil {
		// An omitted selection preserves existing preferences. Never infer
		// consent from partial, null or string-valued fields.
		var v map[string]*bool
		if json.Unmarshal(b.Events, &v) != nil || len(v) != 4 || v["message"] == nil ||
			v["membership"] == nil || v["security"] == nil || v["incoming_call"] == nil {
			return nil
		}
		s.events = &events{*v["message"], *v["membership"], *v["security"], *v["incoming_call"]}
		if *s.events == (events{}) {
			return nil
		}
	}
	return s
}

func (h handler) webBinding(w http.ResponseWriter, r *http.Request) *core.Error {
	actor, failure := h.Auth(r)
	if failure != nil {
		return failure
	}
	headers := r.Header.Values("X-Binding-Revision")
	if len(headers) != 1 || headers[0] == "" || utf8.RuneCountInString(headers[0]) > 64 {
		return core.Invalid()
	}
	var next *settings
	var digest []byte
	if r.Method == http.MethodPut {
		var body webRegistration
		if core.Decode(r, &body) != nil {
			return core.Invalid()
		}
		next = body.settings()
		if next == nil {
			return core.Invalid()
		}
		digest = next.subscription.Digest()
	}
	if actor.Client != "web" {
		return forbidden()
	}
	if next != nil && !h.Policy.Allows(actor.Account, nil) {
		return core.Fail(503, "push_unavailable")
	}
	var saved status
	failure = h.bind(r.Context(), actor, digest, func(tx pgx.Tx) *core.Error {
		var err *core.Error
		saved, err = h.saveWeb(r.Context(), tx, actor, headers[0], digest, next)
		return err
	})
	if failure != nil {
		return failure
	}
	if next == nil {
		w.WriteHeader(http.StatusNoContent)
	} else {
		core.Write(w, 200, saved)
	}
	return nil
}

type webDevice struct {
	ID, Session, Account uuid.UUID
	KeyID, Mode          string
	Ciphertext           []byte
	Bound                time.Time
	Since                boundaries
}

func (d *webDevice) binding() *webBinding {
	if d == nil {
		return nil
	}
	return &webBinding{d.ID, d.KeyID, d.Mode, d.Since.events()}
}

func (h handler) sameSubscription(d *webDevice, s *settings) bool {
	if d == nil || d.KeyID != s.keyID {
		return false
	}
	previous, err := h.Subscription(d.ID, d.Ciphertext)
	return err == nil && previous == s.subscription
}

func (h handler) saveWeb(ctx context.Context, tx pgx.Tx, actor core.Actor, revision string, digest []byte, next *settings) (status, *core.Error) {
	var previous string
	err := tx.QueryRow(ctx, `SELECT COALESCE((SELECT revision FROM web_push_state
        WHERE session_id=$1),'initial')`, actor.Session).Scan(&previous)
	if err != nil {
		return status{}, core.Unavailable()
	}
	rows, err := tx.Query(ctx, `SELECT id,session_id,account_id,web_key_id,web_mode,ciphertext,bound_at,
        web_message_since,web_membership_since,web_security_since,web_call_since
        FROM push_devices WHERE channel='web' AND (session_id=$1 OR digest=$2)
        ORDER BY id FOR UPDATE`, actor.Session, digest)
	if err != nil {
		return status{}, core.Unavailable()
	}
	devices, err := pgx.CollectRows(rows, func(row pgx.CollectableRow) (*webDevice, error) {
		d := new(webDevice)
		err := row.Scan(&d.ID, &d.Session, &d.Account, &d.KeyID, &d.Mode, &d.Ciphertext, &d.Bound,
			&d.Since.Message, &d.Since.Membership, &d.Since.Security, &d.Since.Call)
		return d, err
	})
	if err != nil {
		return status{}, core.Unavailable()
	}
	var current *webDevice
	for _, d := range devices {
		if d.Session == actor.Session {
			current = d
		}
	}
	if previous != revision {
		if next == nil && current == nil {
			// A successful DELETE whose response was lost can be repeated.
			return h.status(actor, previous, nil), nil
		}
		return status{}, core.Fail(409, "binding_conflict")
	}

	switch {
	case next == nil:
		if current != nil {
			if _, err := tx.Exec(ctx, "DELETE FROM push_devices WHERE id=$1", current.ID); err != nil {
				return status{}, core.Unavailable()
			}
			current = nil
		}
	case next.events != nil && next.events.Call && !h.Calls(actor.Account) && (current == nil || current.Since.Call == nil):
		return status{}, core.Fail(409, "incoming_call_unavailable")
	case h.sameSubscription(current, next):
		changed := next.events != nil && current.Since.events() != *next.events
		if current.Mode == next.mode && !changed {
			return h.status(actor, previous, current.binding()), nil
		}
		if changed {
			if err := current.changeEvents(ctx, tx, *next.events); err != nil {
				return status{}, core.Unavailable()
			}
		}
		current.Mode = next.mode
		b := current.Since
		_, err = tx.Exec(ctx, `UPDATE push_devices SET registered_at=clock_timestamp(),web_mode=$2,
            web_message_since=$3,web_membership_since=$4,web_security_since=$5,web_call_since=$6
            WHERE id=$1`, current.ID, current.Mode, b.Message, b.Membership, b.Security, b.Call)
		if err != nil {
			return status{}, core.Unavailable()
		}
	default:
		if next.keyID != h.Policy.KeyID {
			return status{}, core.Fail(409, "vapid_key_changed")
		}
		for _, d := range devices {
			if d.Session != actor.Session {
				live, err := h.Allowed(ctx, d.Account, d.Session, "web", nil)
				if err != nil {
					return status{}, core.Public(err)
				}
				if live {
					return status{}, core.Fail(409, "binding_conflict")
				}
			}
			if _, err := tx.Exec(ctx, "DELETE FROM push_devices WHERE id=$1", d.ID); err != nil {
				return status{}, core.Unavailable()
			}
		}
		current = &webDevice{ID: uuid.New(), KeyID: next.keyID, Mode: next.mode}
		if next.events != nil {
			if err := current.changeEvents(ctx, tx, *next.events); err != nil {
				return status{}, core.Unavailable()
			}
		}
		encrypted := h.Seal(next.subscription.Encode(), append([]byte("web:"), current.ID[:]...))
		b := current.Since
		_, err = tx.Exec(ctx, `INSERT INTO push_devices
            (id,account_id,session_id,channel,digest,ciphertext,web_mode,web_key_id,
                web_message_since,web_membership_since,web_security_since,web_call_since)
            VALUES ($1,$2,$3,'web',$4,$5,$6,$7,$8,$9,$10,$11)`,
			current.ID, actor.Account, actor.Session, digest, encrypted, current.Mode, current.KeyID,
			b.Message, b.Membership, b.Security, b.Call)
		if err != nil {
			return status{}, core.Unavailable()
		}
	}
	// A DELETE before the first binding still fences any older in-flight PUT.
	revision = uuid.NewString()
	_, err = tx.Exec(ctx, `INSERT INTO web_push_state(session_id,revision) VALUES ($1,$2)
        ON CONFLICT (session_id) DO UPDATE SET revision=excluded.revision`, actor.Session, revision)
	if err != nil {
		return status{}, core.Unavailable()
	}
	return h.status(actor, revision, current.binding()), nil
}

func (d *webDevice) changeEvents(ctx context.Context, tx pgx.Tx, selection events) error {
	var now time.Time
	if err := tx.QueryRow(ctx, "SELECT clock_timestamp()").Scan(&now); err != nil {
		return err
	}
	d.Since = d.Since.change(selection, d.Bound, now)
	if d.Bound.IsZero() || (selection.Message && selection.Membership && selection.Security) {
		return nil
	}
	_, err := tx.Exec(ctx, `DELETE FROM push_jobs WHERE device_id=$1 AND (
        (NOT $2 AND message_id IS NOT NULL) OR (NOT $3 AND membership_seq IS NOT NULL)
        OR (NOT $4 AND event_id IS NOT NULL))`, d.ID, selection.Message, selection.Membership, selection.Security)
	return err
}

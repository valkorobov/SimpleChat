package calls

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"net/http"
	"sync"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"

	"simplechat/notifications/internal/core"
)

const reserve = 30 * time.Second

type owner struct {
	Account  uuid.UUID `json:"account_id"`
	Session  uuid.UUID `json:"session_id"`
	Room     uuid.UUID `json:"room_id"`
	Endpoint uuid.UUID `json:"endpoint_id"`
	Seat     uuid.UUID `json:"seat_id"`
}
type activity struct {
	owner
	id       uuid.UUID
	version  int64
	sealed   []byte
	approved *int64
}
type admission struct {
	Status  string    `json:"status"`
	Expires time.Time `json:"expires_at"`
}

func (h *server) check(ctx context.Context, o owner) (*admission, error) {
	var state *admission
	if err := h.RPC.Post(ctx, "/internal/calls/activity-verify", o, &state); err != nil {
		return nil, err
	}
	if state != nil && (state.Expires.IsZero() || state.Status != "waiting" && state.Status != "approved") {
		return nil, core.Unavailable()
	}
	return state, nil
}
func (h *server) activity(w http.ResponseWriter, r *http.Request) *core.Error {
	ctx := r.Context()
	actor, e := h.Auth(r)
	if e != nil {
		return e
	}
	id, err := uuid.Parse(r.PathValue("binding_id"))
	if err != nil {
		return core.Invalid()
	}
	if actor.Client != "ios" {
		return core.Fail(403, "forbidden")
	}
	if r.Method == "DELETE" {
		err = pgx.BeginFunc(ctx, h.DB, func(tx pgx.Tx) error {
			if err := core.Lock(ctx, tx, actor.Session); err != nil {
				return err
			}
			_, err := tx.Exec(ctx, "DELETE FROM call_activities WHERE id=$1 AND session_id=$2 AND account_id=$3", id, actor.Session, actor.Account)
			return err
		})
		if err != nil {
			return core.Unavailable()
		}
		core.Write(w, 204, nil)
		return nil
	}
	var data struct {
		Room     uuid.UUID `json:"room_id"`
		Endpoint uuid.UUID `json:"endpoint_id"`
		Seat     uuid.UUID `json:"seat_id"`
		Version  int64     `json:"version"`
		Token    string    `json:"token"`
	}
	if core.Decode(r, &data) != nil || data.Room == uuid.Nil || data.Seat == uuid.Nil || data.Endpoint == uuid.Nil || data.Version <= 0 || data.Version >= 1<<53 {
		return core.Invalid()
	}
	token, err := hex.DecodeString(data.Token)
	if err != nil || len(token) < 16 || len(token) > 256 {
		return core.Invalid()
	}
	if !h.enabledActivity {
		return core.Fail(503, "push_unavailable")
	}
	o := owner{actor.Account, actor.Session, data.Room, data.Endpoint, data.Seat}
	err = pgx.BeginFunc(ctx, h.DB, func(tx pgx.Tx) error {
		if err := core.Lock(ctx, tx, o.Session); err != nil {
			return err
		}
		ok, err := h.Allowed(ctx, o.Account, o.Session, "ios", &actor.Generation)
		if err != nil {
			return err
		}
		if !ok {
			return core.Fail(401, "unauthorized")
		}
		state, err := h.check(ctx, o)
		if err != nil {
			return err
		}
		if state == nil {
			return core.Fail(404, "room_unavailable")
		}
		digest := sha256.Sum256(token)
		var previous owner
		var previousVersion int64
		var previousDigest []byte
		err = tx.QueryRow(ctx, `SELECT account_id,session_id,room_id,endpoint_id,seat_id,version,digest
   FROM call_activities WHERE id=$1 FOR UPDATE`, id).Scan(&previous.Account, &previous.Session, &previous.Room, &previous.Endpoint, &previous.Seat, &previousVersion, &previousDigest)
		sealed := h.Seal(token, append([]byte("activity:"), id[:]...))
		expires := state.Expires.Add(reserve)
		if errors.Is(err, pgx.ErrNoRows) {
			_, err = tx.Exec(ctx, `INSERT INTO call_activities
    (id,account_id,session_id,room_id,endpoint_id,seat_id,version,digest,ciphertext,expires_at)
    VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)`, id, o.Account, o.Session, o.Room, o.Endpoint, o.Seat, data.Version, digest[:], sealed, expires)
			return err
		}
		if err != nil {
			return err
		}
		same := bytes.Equal(digest[:], previousDigest)
		if previous != o || data.Version < previousVersion || data.Version == previousVersion && !same {
			return core.Fail(409, "room_conflict")
		}
		if data.Version == previousVersion {
			return nil
		}
		if same {
			_, err = tx.Exec(ctx, `UPDATE call_activities SET version=$2,approved_version=CASE WHEN approved_version IS NOT NULL THEN $2::bigint END WHERE id=$1`, id, data.Version)
		} else {
			_, err = tx.Exec(ctx, `UPDATE call_activities SET version=$2,digest=$3,ciphertext=$4,expires_at=$5 WHERE id=$1`, id, data.Version, digest[:], sealed, expires)
		}
		return err
	})
	if err != nil {
		var pg *pgconn.PgError
		if errors.As(err, &pg) && pg.Code == "23505" {
			return core.Fail(409, "room_conflict")
		}
		return core.Public(err)
	}
	// Approval can arrive before the first registration commits.
	h.schedule([]uuid.UUID{o.Seat})
	core.Write(w, 204, nil)
	return nil
}

func (h *server) changed(w http.ResponseWriter, r *http.Request) *core.Error {
	var req struct {
		Seats []uuid.UUID `json:"seats"`
	}
	if core.Decode(r, &req) != nil || len(req.Seats) < 1 || len(req.Seats) > 24 {
		return core.Invalid()
	}
	h.schedule(req.Seats)
	core.Write(w, 204, nil)
	return nil
}
func (h *server) schedule(seats []uuid.UUID) {
	if !h.enabledActivity {
		return
	}
	if !h.start(h.activities, 12*time.Second, func(ctx context.Context) {
		rows, err := h.DB.Query(ctx, `SELECT id,account_id,session_id,room_id,endpoint_id,seat_id,version,ciphertext,approved_version
    FROM call_activities WHERE seat_id=ANY($1::uuid[]) AND expires_at>now()`, seats)
		if err != nil {
			h.Monitor.Failure(ctx, "postgres")
			return
		}
		list, err := pgx.CollectRows(rows, func(row pgx.CollectableRow) (activity, error) {
			var a activity
			err := row.Scan(&a.id, &a.Account, &a.Session, &a.Room, &a.Endpoint, &a.Seat, &a.version, &a.sealed, &a.approved)
			return a, err
		})
		if err != nil {
			h.Monitor.Failure(ctx, "postgres")
			return
		}
		var wg sync.WaitGroup
		for _, a := range list {
			wg.Go(func() {
				call, cancel := context.WithTimeout(ctx, 10*time.Second)
				defer cancel()
				select {
				case <-call.Done():
					return
				case h.slots <- struct{}{}:
				}
				defer func() { <-h.slots }()
				if err := h.notify(call, a); err != nil {
					h.Monitor.Failure(call, "calls.activity")
				}
			})
		}
		wg.Wait()
	}) {
		event(h.ctx, "activity_busy")
	}
}

const current = "id=$1 AND version=$2 AND ciphertext=$3"

func (h *server) notify(ctx context.Context, a activity) error {
	ok, err := h.Allowed(ctx, a.Account, a.Session, "ios", nil)
	if err != nil || !ok {
		return err
	}
	state, err := h.check(ctx, a.owner)
	if err != nil || state != nil && state.Status == "waiting" {
		return err
	}
	var until int64
	var claim pgconn.CommandTag
	if state != nil {
		until = state.Expires.Unix()
		claim, err = h.DB.Exec(ctx, `UPDATE call_activities SET approved_version=version,expires_at=$4 WHERE `+current+` AND approved_version IS DISTINCT FROM version`,
			a.id, a.version, a.sealed, state.Expires.Add(reserve))
	} else {
		claim, err = h.DB.Exec(ctx, "DELETE FROM call_activities WHERE "+current, a.id, a.version, a.sealed)
	}
	if err != nil || claim.RowsAffected() == 0 {
		return err
	}
	token, err := h.Open(a.sealed, append([]byte("activity:"), a.id[:]...))
	if err != nil {
		return err
	}
	result := h.apns.SendAdmission(ctx, uuid.New(), hex.EncodeToString(token), until, a.approved == nil)
	if result.Invalid {
		_, err = h.DB.Exec(ctx, "DELETE FROM call_activities WHERE "+current, a.id, a.version, a.sealed)
	}
	if result.Error != "" {
		event(ctx, "activity_failed")
	} else {
		event(ctx, "activity_sent")
	}
	return err
}

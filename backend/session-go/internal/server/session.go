// Package server verifies access tokens for other SimpleChat services.
// Issuance, rotation and revocation remain in Identity.
package server

import (
	"context"
	"crypto/sha256"
	"errors"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

type request struct {
	Token      string
	Client     string
	Activity   bool
	ExpectedID *string
	IP         *string
}

// Session is the internal wire format, not a row from the sessions table.
// Device details are never queried, including during an activity update.
type session struct {
	ID              string     `json:"session_id"`
	AccountID       string     `json:"account_id"`
	Client          string     `json:"client"`
	Generation      int        `json:"generation"`
	LastActivity    time.Time  `json:"last_user_activity_at"`
	Expires         time.Time  `json:"access_expires_at"`
	Revoked         *time.Time `json:"revoked_at"`
	Created         time.Time  `json:"created_at"`
	Device          device     `json:"device"`
	RestrictedUntil *time.Time `json:"restricted_until"`
}

type device struct {
	Name    string  `json:"device_name"`
	OS      *string `json:"os"`
	Version *string `json:"version"`
	IP      *string `json:"ip"`
	Region  *string `json:"region"`
}

type preview struct {
	ID      int64     `json:"id"`
	Kind    string    `json:"kind"`
	Created time.Time `json:"created_at"`
	Count   int       `json:"count"`
	Unread  int64     `json:"unread_count"`
}

type inboxResponse struct {
	Session session  `json:"session"`
	Preview *preview `json:"preview"`
}

var denied = errors.New("invalid session")

const (
	inactivity = 90 * 24 * time.Hour
	retention  = 90 * 24 * time.Hour
)

func (s session) active(q request, now time.Time) bool {
	return s.Client == q.Client && (q.ExpectedID == nil || *q.ExpectedID == s.ID) &&
		s.Revoked == nil && now.Before(s.Expires) && now.Before(s.LastActivity.Add(inactivity))
}

type database struct {
	pool *pgxpool.Pool
	now  func() time.Time
}

// Resolve reads before consulting the clock, as in Identity. A successful
// touch must not change the snapshot returned to the caller.
func (db database) resolve(ctx context.Context, q request, t timings) (session, bool, error) {
	digest := sha256.Sum256([]byte(q.Token))
	var s session
	var updated bool
	err := db.transaction(ctx, pgx.TxOptions{}, t, "", func(tx pgx.Tx) error {
		start := t.start()
		err := tx.QueryRow(ctx, `SELECT id::text, account_id::text, client, generation,
			last_user_activity_at, access_expires_at, revoked_at, created_at, restricted_until
			FROM sessions WHERE access_hash=$1`, digest[:]).Scan(&s.ID, &s.AccountID, &s.Client, &s.Generation,
			&s.LastActivity, &s.Expires, &s.Revoked, &s.Created, &s.RestrictedUntil)
		t.observe("sql", start)
		if errors.Is(err, pgx.ErrNoRows) {
			return denied
		}
		if err != nil {
			return err
		}
		now := db.now().UTC()
		if !s.active(q, now) {
			return denied
		}
		s.Device.Name = "Unknown"
		if q.Activity && now.Sub(s.LastActivity) >= time.Minute {
			start := t.start()
			tag, err := tx.Exec(ctx, `UPDATE sessions SET last_user_activity_at=$2, ip=$3, region=NULL
				WHERE id=$1 AND last_user_activity_at < $2 AND revoked_at IS NULL`, s.ID, now, q.IP)
			t.observe("touch", start)
			updated = err == nil && tag.RowsAffected() == 1
			return err
		}
		return nil
	})
	return s, updated && err == nil, err
}

// Preview runs after resolve has committed. Even if this read fails, the
// user's activity is already recorded, as in the two-RPC implementation.
func (db database) preview(ctx context.Context, account string, t timings) (*preview, error) {
	var result *preview
	opts := pgx.TxOptions{IsoLevel: pgx.RepeatableRead, AccessMode: pgx.ReadOnly}
	err := db.transaction(ctx, opts, t, "preview_", func(tx pgx.Tx) error {
		var p preview
		start := t.start()
		err := tx.QueryRow(ctx, `SELECT id, kind, created_at, count,
			(SELECT count(*) FROM security_events
			 WHERE account_id=$1 AND created_at>$2 AND important AND NOT superseded
			   AND id > coalesce((SELECT last_read_id FROM security_preferences WHERE account_id=$1), 0))
			FROM security_events
			WHERE account_id=$1 AND created_at>$2 AND important AND NOT superseded
			ORDER BY id DESC LIMIT 1`, account, db.now().UTC().Add(-retention)).
			Scan(&p.ID, &p.Kind, &p.Created, &p.Count, &p.Unread)
		t.observe("preview_sql", start)
		if errors.Is(err, pgx.ErrNoRows) {
			return nil
		}
		if err == nil {
			result = &p
		}
		return err
	})
	return result, err
}

// Package events maintains the Profile directory. HTTP reads always go
// through Identity, even while the directory is being rebuilt.
package events

import (
	"context"
	"encoding/json"
	jsonv2 "encoding/json/v2"
	"errors"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/twmb/franz-go/pkg/kgo"

	"simplechat/profile/internal/core"
)

const (
	group    = "profile.directory.v1"
	identity = "identity.events.v1"
)

var invalidRecord = errors.New("invalid or misrouted v1 event")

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
	if record.Topic != identity || jsonv2.Unmarshal(record.Value, &e) != nil ||
		e.ID == nil || e.Account == nil || e.Created == nil || e.Payload == nil ||
		e.Topic != identity || e.Account.String() != string(record.Key) {
		return event{}, invalidRecord
	}
	switch e.Kind {
	case "profile.changed", "session.revoked", "user.changed":
		return e, nil
	default:
		return event{}, invalidRecord
	}
}

func (e event) entry() (core.Entry, error) {
	row := core.Entry{AccountID: *e.Account}
	if len(e.Payload) != 3 ||
		json.Unmarshal(e.Payload["username"], &row.Username) != nil ||
		json.Unmarshal(e.Payload["display_name"], &row.DisplayName) != nil ||
		json.Unmarshal(e.Payload["profile_version"], &row.Version) != nil || !row.Valid() {
		return core.Entry{}, invalidRecord
	}
	return row, nil
}

func accept(ctx context.Context, s *core.Service, e event) error {
	if e.Kind != "profile.changed" {
		return nil
	}
	var row core.Entry
	_, versioned := e.Payload["profile_version"]
	if !versioned {
		// Old payloads have no ordering guarantee. Fetch the current version
		// before claiming the event or holding any database connection.
		var err error
		row, err = s.Lookup(ctx, *e.Account)
		if err != nil {
			return err
		}
	}
	return pgx.BeginFunc(ctx, s.DB, func(tx pgx.Tx) error {
		tag, err := tx.Exec(ctx, "INSERT INTO service_inbox(consumer,event_id) VALUES ($1,$2) ON CONFLICT DO NOTHING", group, *e.ID)
		if err != nil || tag.RowsAffected() == 0 {
			return err
		}
		if versioned {
			row, err = e.entry()
			if err != nil {
				return err
			}
		}
		return merge(ctx, tx, []core.Entry{row})
	})
}

type executor interface {
	Exec(context.Context, string, ...any) (pgconn.CommandTag, error)
}

// Each page commits atomically. A delayed snapshot or a redelivery may
// overlap newer events, including a username being assigned to another UUID.
func merge(ctx context.Context, db executor, rows []core.Entry) error {
	ids := make([]uuid.UUID, len(rows))
	names, displays := make([]string, len(rows)), make([]string, len(rows))
	versions := make([]int64, len(rows))
	for i, row := range rows {
		ids[i], names[i], displays[i], versions[i] = row.AccountID, row.Username, row.DisplayName, row.Version
	}
	_, err := db.Exec(ctx, `
		INSERT INTO public_profiles(account_id,username,display_name,profile_version)
		SELECT * FROM unnest($1::uuid[], $2::text[], $3::text[], $4::bigint[])
		ON CONFLICT (account_id) DO UPDATE SET
		    username=excluded.username, display_name=excluded.display_name,
		    profile_version=excluded.profile_version
		WHERE public_profiles.profile_version < excluded.profile_version`,
		ids, names, displays, versions)
	return err
}

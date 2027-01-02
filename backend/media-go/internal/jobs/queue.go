// Package jobs owns Media's durable state. The Kafka consumer only commits a
// command, never network I/O or decoding. A completed row is its replay cache.
package jobs

import (
	"context"
	"encoding/json"
	jsonv2 "encoding/json/v2"
	"errors"
	"regexp"
	"time"
	"unicode/utf8"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

const (
	Group   = "media"
	Results = "media.events.v1"
)

var (
	ErrCommand = errors.New("invalid or conflicting media command")
	extension  = regexp.MustCompile(`^([.][a-z0-9]{2,4})?$`)
)

type Execute func(ctx context.Context, asset, kind string, payload json.RawMessage) (string, json.RawMessage, error)

type Queue struct {
	DB               *pgxpool.Pool
	Execute          Execute
	Ready, Published Signal
}

type deletion struct {
	Upload   *uuid.UUID `json:"upload_id"`
	Private  *bool      `json:"private"`
	Incoming *bool      `json:"incoming"`
	Cleanup  string     `json:"_cleanup_after,omitempty"`
}

// Normalize the wire command before storage. Only the worker may set a local
// _cleanup_after marker. Missing boolean flags are different from false.
func normalize(kind string, data json.RawMessage) (uuid.UUID, json.RawMessage, error) {
	var upload *uuid.UUID
	var value any
	switch kind {
	case "media.process":
		var args struct {
			Upload *uuid.UUID `json:"upload_id"`
			Kind   string     `json:"kind"`
			MIME   *string    `json:"mime"`
			Size   int64      `json:"size"`
			Suffix *string    `json:"suffix"`
		}
		if jsonv2.Unmarshal(data, &args) != nil || args.MIME == nil || utf8.RuneCountInString(*args.MIME) > 128 ||
			args.Size < 1 || args.Size > 100<<20 || args.Suffix == nil || !extension.MatchString(*args.Suffix) {
			return uuid.Nil, nil, ErrCommand
		}
		switch args.Kind {
		case "photo", "video", "voice", "avatar", "file":
		default:
			return uuid.Nil, nil, ErrCommand
		}
		upload, value = args.Upload, args
	case "media.copy":
		var args struct {
			Upload  *uuid.UUID `json:"upload_id"`
			Source  *uuid.UUID `json:"source_id"`
			Preview *bool      `json:"preview"`
			Size    *int64     `json:"size"`
		}
		if jsonv2.Unmarshal(data, &args) != nil || args.Source == nil || args.Size == nil || args.Preview == nil {
			return uuid.Nil, nil, ErrCommand
		}
		upload, value = args.Upload, args
	case "media.delete":
		var args deletion
		if jsonv2.Unmarshal(data, &args) != nil || args.Private == nil || args.Incoming == nil {
			return uuid.Nil, nil, ErrCommand
		}
		args.Cleanup = ""
		upload, value = args.Upload, args
	default:
		return uuid.Nil, nil, ErrCommand
	}
	if upload == nil {
		return uuid.Nil, nil, ErrCommand
	}
	raw, err := json.Marshal(value)
	return *upload, raw, err
}

func emit(ctx context.Context, tx pgx.Tx, key, kind string, payload json.RawMessage) error {
	_, err := tx.Exec(ctx, `INSERT INTO service_outbox(topic,key,kind,payload,traceparent)
            VALUES ($1,$2,$3,$4,nullif($5,''))`, Results, key, kind, payload, Parent(ctx))
	return err
}

// Accept claims the inbox marker in the same transaction as the job or
// replayed result. Only the successful committer may wake a local waiter.
func (q Queue) Accept(ctx context.Context, id, key uuid.UUID, kind string, data json.RawMessage) error {
	var wake Signal
	err := pgx.BeginFunc(ctx, q.DB, func(tx pgx.Tx) error {
		tag, err := tx.Exec(ctx, `INSERT INTO service_inbox(consumer,event_id)
               VALUES ($1,$2) ON CONFLICT DO NOTHING`, Group, id)
		if err != nil || tag.RowsAffected() == 0 {
			return err
		}
		wake, err = q.schedule(ctx, tx, key.String(), kind, data)
		return err
	})
	if err == nil {
		wake.Notify()
	}
	return err
}

func (q Queue) schedule(ctx context.Context, tx pgx.Tx, key, kind string, data json.RawMessage) (Signal, error) {
	upload, payload, err := normalize(kind, data)
	if err != nil {
		return nil, err
	}
	now := time.Now().UTC()
	tag, err := tx.Exec(ctx, `INSERT INTO media_jobs(id,kind,payload,available_at,traceparent)
        VALUES ($1,$2,$3,$4,nullif($5,'')) ON CONFLICT(id) DO NOTHING`, key, kind, payload, now, Parent(ctx))
	if err != nil || tag.RowsAffected() == 1 {
		return q.Ready, err
	}
	var oldKind, oldUpload string
	var previous json.RawMessage
	var leased, due bool
	err = tx.QueryRow(ctx, `SELECT kind,payload,payload->>'upload_id',lease IS NOT NULL,
        coalesce(available_at <= $2,false) FROM media_jobs WHERE id=$1 FOR UPDATE`, key, now).
		Scan(&oldKind, &previous, &oldUpload, &leased, &due)
	if err != nil {
		return nil, err
	}
	if oldUpload != upload.String() {
		return nil, ErrCommand
	}
	if kind != "media.delete" {
		// Reissued commands cannot overwrite completed or cancelled work.
		switch oldKind {
		case "media.ready", "media.copied", "media.rejected":
			return q.Published, emit(ctx, tx, key, oldKind, previous)
		}
		return nil, nil
	}
	changed := true
	if oldKind == "media.delete" || oldKind == "media.deleted" {
		payload, changed, err = mergeDelete(previous, payload)
		if err != nil {
			return nil, err
		}
		if oldKind == "media.deleted" && !changed {
			return q.Published, emit(ctx, tx, key, oldKind, previous)
		}
	}
	// Never race an active writer. Its completion will notice the change
	// and schedule a deletion. A crashed writer is covered by lease expiry.
	ready := !leased && (changed || !due)
	_, err = tx.Exec(ctx, `UPDATE media_jobs SET kind='media.delete',payload=$2,traceparent=nullif($3,''),
        available_at=CASE WHEN $4 THEN $5 ELSE available_at END WHERE id=$1`, key, payload, Parent(ctx), ready, now)
	if ready {
		return q.Ready, err
	}
	return nil, err
}

// Merge into the stored value to preserve a cleanup requested by a late
// decoder even if Chat reissues a staging-only deletion in the meantime.
func mergeDelete(previous, incoming json.RawMessage) (json.RawMessage, bool, error) {
	var old, add deletion
	if json.Unmarshal(previous, &old) != nil || json.Unmarshal(incoming, &add) != nil ||
		old.Private == nil || old.Incoming == nil || add.Private == nil || add.Incoming == nil {
		return nil, false, ErrCommand
	}
	changed := (*add.Private && !*old.Private) || (*add.Incoming && !*old.Incoming)
	*old.Private = *old.Private || *add.Private
	*old.Incoming = *old.Incoming || *add.Incoming
	raw, err := json.Marshal(old)
	return raw, changed, err
}

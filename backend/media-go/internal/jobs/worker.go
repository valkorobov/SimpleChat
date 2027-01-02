package jobs

import (
	"context"
	"encoding/json"
	"errors"
	"log"
	"time"

	"github.com/jackc/pgx/v5"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/trace"
)

type task struct {
	key, lease, kind, traceparent string
	payload                       json.RawMessage
	due                           *time.Time
}

// A single, implicitly committed statement takes the lease. A locked row
// due now must not cause a spin. Only future retries affect the next wake.
func (q Queue) claim(ctx context.Context, now time.Time) (task, *time.Time, error) {
	var t task
	var next *time.Time
	err := q.DB.QueryRow(ctx, `
        WITH due AS (
            SELECT id,available_at FROM media_jobs WHERE available_at <= $1
            ORDER BY available_at LIMIT 1 FOR UPDATE SKIP LOCKED
        ), claimed AS (
            UPDATE media_jobs j SET lease=gen_random_uuid(),available_at=$1::timestamptz+interval '15 minutes'
            FROM due WHERE j.id=due.id
            RETURNING j.id,j.lease,j.kind,j.payload,j.traceparent,due.available_at
        )
        SELECT coalesce(id::text,''),coalesce(lease::text,''),coalesce(kind,''),payload,
            coalesce(traceparent,''),available_at,deadline
        FROM (SELECT min(available_at) AS deadline FROM media_jobs WHERE available_at > $1) upcoming
        LEFT JOIN claimed ON true`, now).Scan(&t.key, &t.lease, &t.kind, &t.payload, &t.traceparent, &t.due, &next)
	return t, next, err
}

func (q Queue) Run(ctx context.Context) {
	for ctx.Err() == nil {
		q.Ready.Clear()
		if err := q.step(ctx); err != nil && ctx.Err() == nil {
			Failure(ctx, "postgres")
			log.Print("Media queue unavailable, retrying")
			select {
			case <-ctx.Done():
				return
			case <-time.After(5 * time.Second):
			}
		}
	}
}

func (q Queue) step(ctx context.Context) error {
	now := time.Now().UTC()
	call, cancel := context.WithTimeout(ctx, 10*time.Second)
	t, next, err := q.claim(call, now)
	cancel()
	if err != nil {
		return err
	}
	if t.key == "" {
		Check(ctx, Group, "empty")
		delay := 2 * time.Second
		if next != nil {
			delay = min(delay, time.Until(*next))
		}
		q.Ready.Wait(ctx, Group, delay)
		return nil
	}
	Check(ctx, Group, "claimed")
	ObserveWait(ctx, Group, now.Sub(*t.due))
	ctx, span := Start(ctx, "media.job", t.traceparent, trace.SpanKindInternal)
	defer span.End()

	// External I/O never holds the database connection. Reserve time to
	// finish before another worker can claim the job after a long outage.
	work, stop := context.WithDeadline(ctx, now.Add(14*time.Minute))
	kind, payload, execErr := q.Execute(work, t.key, t.kind, t.payload)
	stop()
	if execErr != nil {
		span.SetStatus(codes.Error, "")
		if ctx.Err() == nil {
			Failure(ctx, "media.job")
			log.Print("Media storage, scanner or processor unavailable, retrying")
		}
		kind, payload = "", nil
	}
	// A graceful shutdown releases an interrupted job for retry. A crash
	// during this transaction is covered by the original durable lease.
	finish, done := context.WithTimeout(context.WithoutCancel(ctx), 3*time.Second)
	defer done()
	return q.complete(finish, t, now, kind, payload)
}

func (q Queue) complete(ctx context.Context, t task, claimed time.Time, kind string, payload json.RawMessage) error {
	publish := false
	err := pgx.BeginFunc(ctx, q.DB, func(tx pgx.Tx) error {
		var sameLease, sameWork bool
		err := tx.QueryRow(ctx, `SELECT lease IS NOT DISTINCT FROM $2, kind=$3 AND payload=$4
            FROM media_jobs WHERE id=$1 FOR UPDATE`, t.key, t.lease, t.kind, t.payload).Scan(&sameLease, &sameWork)
		if errors.Is(err, pgx.ErrNoRows) {
			return nil
		}
		if err != nil {
			return err
		}
		if !sameLease {
			if t.kind != "media.process" && t.kind != "media.copy" {
				return nil
			}
			// A late decoder may have written private keys after deletion.
			// If cleanup is leased, change its payload to force another pass
			// when it returns. Never take away the new worker's lease.
			_, err = tx.Exec(ctx, `UPDATE media_jobs SET kind='media.delete',
                    payload=CASE WHEN lease IS NULL THEN payload
                        ELSE payload || jsonb_build_object('_cleanup_after',$2::text) END,
                    available_at=CASE WHEN lease IS NULL THEN $3 ELSE available_at END
                WHERE id=$1 AND kind IN ('media.delete','media.deleted') AND payload->'private'='true'::jsonb`,
				t.key, t.lease, claimed)
			return err
		}
		if !sameWork || kind == "" {
			// A deletion that overtook an active writer is due immediately.
			// A transient failure retries 30s after acquisition.
			when := claimed
			if sameWork {
				when = when.Add(30 * time.Second)
			}
			_, err = tx.Exec(ctx, `UPDATE media_jobs SET lease=NULL,available_at=$2 WHERE id=$1`, t.key, when)
			return err
		}
		if kind == "media.deleted" {
			// Never leak _cleanup_after into Chat, even for an old Python job.
			_, payload, err = normalize("media.delete", t.payload)
			if err != nil {
				return err
			}
		}
		_, err = tx.Exec(ctx, `UPDATE media_jobs SET lease=NULL,available_at=NULL,kind=$2,payload=$3 WHERE id=$1`,
			t.key, kind, payload)
		if err != nil {
			return err
		}
		publish = true
		return emit(ctx, tx, t.key, kind, payload)
	})
	if err == nil && publish {
		q.Published.Notify()
	}
	return err
}

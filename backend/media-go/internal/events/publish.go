package events

import (
	"context"
	"encoding/json"
	"errors"
	"log"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/twmb/franz-go/pkg/kgo"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/metric"
	"go.opentelemetry.io/otel/trace"

	"simplechat/media/internal/jobs"
)

type producer interface {
	ProduceSync(context.Context, ...*kgo.Record) kgo.ProduceResults
}

func publish(ctx context.Context, q jobs.Queue, p producer) {
	delay := time.Second
	for ctx.Err() == nil {
		q.Published.Clear()
		call, stop := context.WithTimeout(ctx, 15*time.Second)
		n, err := publishBatch(call, q.DB, p)
		stop()
		if err != nil {
			if ctx.Err() != nil {
				return
			}
			jobs.Failure(ctx, "kafka.publish")
			log.Print("Media outbox unavailable, retrying")
			if pause(ctx, delay) != nil {
				return
			}
			delay = min(delay*2, 15*time.Second)
			continue
		}
		delay = time.Second
		if n < batchLimit {
			q.Published.Wait(ctx, "outbox", 500*time.Millisecond)
		}
	}
}

// Use the Python publisher's advisory lock and a fresh snapshot after
// acquiring it. An ambiguous acknowledgement leaves the whole batch intact.
// Chat deduplicates replayed results using their existing event IDs.
func publishBatch(ctx context.Context, db *pgxpool.Pool, p producer) (int, error) {
	n := 0
	err := pgx.BeginFunc(ctx, db, func(tx pgx.Tx) error {
		var locked *bool
		if err := tx.QueryRow(ctx, `SELECT CASE WHEN EXISTS
            (SELECT 1 FROM service_outbox WHERE owner=current_user)
            THEN pg_try_advisory_xact_lock(hashtextextended(current_user::text,70156)) END`).Scan(&locked); err != nil {
			return err
		}
		if locked == nil {
			jobs.Check(ctx, "outbox", "empty")
			return nil
		}
		if !*locked {
			jobs.Check(ctx, "outbox", "busy")
			return nil
		}
		rows, err := tx.Query(ctx, `SELECT id,event_id,topic,key,kind,payload,created_at,coalesce(traceparent,'')
            FROM service_outbox WHERE owner=current_user ORDER BY id LIMIT $1`, batchLimit)
		if err != nil {
			return err
		}
		batch, err := pgx.CollectRows(rows, func(row pgx.CollectableRow) (pending, error) {
			var r pending
			e := &r.event
			err := row.Scan(&r.id, &e.ID, &e.Topic, &e.Key, &e.Kind, &e.Payload, &e.Created, &r.parent)
			return r, err
		})
		if err != nil {
			return err
		}
		if len(batch) == 0 {
			jobs.Check(ctx, "outbox", "empty")
			return nil
		}
		jobs.Check(ctx, "outbox", "claimed")
		jobs.ObserveWait(ctx, "outbox", time.Since(*batch[0].Created))
		if err = send(ctx, p, batch); err != nil {
			return err
		}
		ids := make([]int64, len(batch))
		for i, row := range batch {
			ids[i] = row.id
		}
		tag, err := tx.Exec(ctx, `DELETE FROM service_outbox WHERE owner=current_user AND id=ANY($1::bigint[])`, ids)
		if err != nil {
			return err
		}
		if tag.RowsAffected() != int64(len(batch)) {
			return errors.New("incomplete Media acknowledgement")
		}
		n = len(batch)
		return nil
	})
	if err != nil {
		return 0, err
	}
	if n > 0 {
		processed.Add(ctx, int64(n), metric.WithAttributes(attribute.String("operation", "publish"), attribute.String("topic", jobs.Results)))
	}
	return n, nil
}

type pending struct {
	event
	id     int64
	parent string
}

func send(ctx context.Context, p producer, batch []pending) (err error) {
	records := make([]*kgo.Record, len(batch))
	for i, row := range batch {
		if row.Topic != jobs.Results {
			return errors.New("unexpected Media result topic")
		}
		spanCtx, span := jobs.Start(ctx, "kafka.publish", row.parent, trace.SpanKindProducer,
			attribute.String("messaging.system", "kafka"),
			attribute.String("messaging.destination.name", row.Topic))
		defer func() {
			if err != nil {
				span.SetStatus(codes.Error, "")
			}
			span.End()
		}()
		created := row.Created.UTC()
		row.Created = &created
		data, e := json.Marshal(row.event)
		if e != nil {
			return e
		}
		record := &kgo.Record{Topic: row.Topic, Key: []byte(row.Key.String()), Value: data}
		if parent := jobs.Parent(spanCtx); parent != "" {
			record.Headers = []kgo.RecordHeader{{Key: "traceparent", Value: []byte(parent)}}
		}
		records[i] = record
	}
	call, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	results := p.ProduceSync(call, records...)
	if len(results) != len(records) {
		return errors.New("incomplete Kafka delivery")
	}
	return results.FirstErr()
}

// Register asynchronous gauges so a stack without metrics does no extra
// database work. The observer never holds a publisher or job lock.
func observeOutbox(db *pgxpool.Pool) func() {
	depth, _ := meter.Int64ObservableGauge("simplechat.outbox.pending")
	oldest, _ := meter.Float64ObservableGauge("simplechat.outbox.oldest", metric.WithUnit("s"))
	reg, err := meter.RegisterCallback(func(ctx context.Context, obs metric.Observer) error {
		call, stop := context.WithTimeout(ctx, 2*time.Second)
		defer stop()
		var count int64
		var age float64
		if err := db.QueryRow(call, `SELECT count(*),coalesce(extract(epoch from now()-min(created_at)),0)::float8
            FROM service_outbox WHERE owner=current_user`).Scan(&count, &age); err != nil {
			return errors.New("Media outbox metrics unavailable")
		}
		obs.ObserveInt64(depth, count)
		obs.ObserveFloat64(oldest, max(0, age))
		return nil
	}, depth, oldest)
	return func() {
		if err == nil {
			_ = reg.Unregister()
		}
	}
}

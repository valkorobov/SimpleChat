package worker

import (
	"context"
	"sync"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/metric"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/trace"

	"simplechat/notifications/internal/core"
)

var (
	meter     = otel.Meter("simplechat")
	checks, _ = meter.Int64Counter("simplechat.queue.checks")
	wakes, _  = meter.Int64Counter("simplechat.queue.wakes")
	// Match the Python exporter so existing p95 queries can span a rollout.
	waitTime, _ = meter.Float64Histogram("simplechat.queue.wait", metric.WithUnit("s"),
		metric.WithExplicitBucketBoundaries(.01, .05, .1, .25, .5, 1, 2, 5, 10, 30, 60))
	duration, _ = meter.Float64Histogram("simplechat.push.attempt.duration", metric.WithUnit("s"),
		metric.WithExplicitBucketBoundaries(.01, .05, .1, .25, .5, 1, 2, 5, 10, 20))
	ready, _  = meter.Int64Gauge("simplechat.push.ready")
	oldest, _ = meter.Float64Gauge("simplechat.push.oldest", metric.WithUnit("s"))
)

func labels(key, value string) metric.MeasurementOption {
	return metric.WithAttributes(attribute.String(key, value))
}
func check(ctx context.Context, channel, result string) {
	checks.Add(ctx, 1, labels("queue", channel), labels("result", result))
}

func (d delivery) deliver(ctx context.Context, l lease) {
	start := time.Now()
	opts := []trace.SpanStartOption{trace.WithAttributes(attribute.String("channel", l.channel))}
	if l.parent != "" {
		remote := propagation.TraceContext{}.Extract(ctx, propagation.MapCarrier{"traceparent": l.parent})
		if sc := trace.SpanContextFromContext(remote); sc.IsValid() {
			ctx = remote
			opts = append(opts, trace.WithLinks(trace.Link{SpanContext: sc}))
		}
	}
	ctx, span := otel.Tracer("simplechat").Start(ctx, "push.deliver", opts...)
	defer span.End()
	ctx, cancel := context.WithTimeout(ctx, 55*time.Second)
	defer cancel()
	result, err := d.attempt(ctx, l)
	if err != nil {
		result = "error"
		d.Monitor.Failure(ctx, "notifications.delivery")
	}
	duration.Record(ctx, time.Since(start).Seconds(), labels("channel", l.channel), labels("result", result))
}

// A local commit can arrive while a claim still sees an empty snapshot.
// Drain the old hint before the query, never after. The timer also picks up
// retries and jobs committed by another process.
func waitForJob(ctx context.Context, channel string, signal <-chan struct{}, poll func(context.Context) (*lease, error)) (*lease, error) {
	for ctx.Err() == nil {
		select {
		case <-signal:
		default:
		}
		query, cancel := context.WithTimeout(ctx, 5*time.Second)
		job, err := poll(query)
		cancel()
		if job != nil || err != nil {
			return job, err
		}
		source := "signal"
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(time.Second):
			source = "timer"
		case <-signal:
		}
		wakes.Add(ctx, 1, labels("queue", channel), labels("source", source))
	}
	return nil, ctx.Err()
}

// Exactly one idle dispatcher per channel. Reserve capacity before claiming a
// job so provider backpressure never consumes the lease of an unsent job.
func (d delivery) dispatch(ctx context.Context, channel string, n int) {
	slots := make(chan struct{}, n)
	var workers sync.WaitGroup
	defer workers.Wait()
	poll := func(query context.Context) (*lease, error) {
		return claim(query, d.Service, channel)
	}
	for ctx.Err() == nil {
		select {
		case <-ctx.Done():
			return
		case slots <- struct{}{}:
		}
		job, err := waitForJob(ctx, channel, d.Ready(channel), poll)
		if err == nil {
			workers.Go(func() { defer func() { <-slots }(); d.deliver(ctx, *job) })
			continue
		}
		<-slots
		if ctx.Err() != nil {
			return
		}
		d.Monitor.Failure(ctx, "postgres")
		select {
		case <-ctx.Done():
			return
		case <-time.After(time.Second):
		}
	}
}

func periodic(ctx context.Context, s *core.Service, interval time.Duration, fn func(context.Context, *core.Service) error) {
	for ctx.Err() == nil {
		tick, cancel := context.WithTimeout(ctx, interval)
		err := fn(tick, s)
		if err != nil && ctx.Err() == nil {
			s.Monitor.Failure(tick, "postgres")
		}
		cancel()
		select {
		case <-time.After(interval):
		case <-ctx.Done():
			return
		}
	}
}

func Run(ctx context.Context, s *core.Service) {
	var group sync.WaitGroup
	d := delivery{s, s.APNS, s.Web}
	if s.APNS != nil {
		group.Go(func() { d.dispatch(ctx, "apns", 4) })
	}
	if s.Web != nil {
		group.Go(func() { d.dispatch(ctx, "web", 2) })
	}
	if s.Monitor != nil {
		group.Go(func() { periodic(ctx, s, 5*time.Second, observe) })
	}
	periodic(ctx, s, time.Minute, prune)
	group.Wait()
}

func observe(ctx context.Context, s *core.Service) error {
	rows, err := s.DB.Query(ctx, `SELECT d.channel,count(*),extract(epoch from now()-min(j.available_at))::float8
 FROM push_jobs j JOIN push_devices d ON j.device_id=d.id WHERE j.failed_at IS NULL
 AND j.available_at<=now() AND j.created_at>now()-interval '24 hours' GROUP BY d.channel`)
	if err != nil {
		return err
	}
	defer rows.Close()
	type summary struct {
		n   int64
		age float64
	}
	counters := make(map[string]summary)
	for rows.Next() {
		var ch string
		var x summary
		if err := rows.Scan(&ch, &x.n, &x.age); err != nil {
			return err
		}
		counters[ch] = x
	}
	if rows.Err() != nil {
		return rows.Err()
	}
	for _, ch := range []string{"apns", "web"} {
		ready.Record(ctx, counters[ch].n, labels("channel", ch))
		oldest.Record(ctx, counters[ch].age, labels("channel", ch))
	}
	return nil
}

func prune(ctx context.Context, s *core.Service) error {
	_, err := s.DB.Exec(ctx, `WITH expired AS (DELETE FROM call_activities WHERE expires_at<=now())
 DELETE FROM push_jobs WHERE created_at<=now()-interval '24 hours'`)
	if err != nil {
		return err
	}
	if err = pruneClient(ctx, s, "ios", "apns", "voip_devices"); err != nil {
		return err
	}
	return pruneClient(ctx, s, "web", "web", "web_push_state")
}

func pruneClient(ctx context.Context, s *core.Service, client, channel, extra string) error {
	const page = 256
	var cursor *uuid.UUID
	for {
		rows, err := s.DB.Query(ctx, `SELECT session_id FROM push_devices WHERE channel=$1 AND ($2::uuid IS NULL OR session_id>$2)
   UNION SELECT session_id FROM `+extra+` WHERE ($2::uuid IS NULL OR session_id>$2) ORDER BY session_id LIMIT $3`, channel, cursor, page)
		if err != nil {
			return err
		}
		ids, err := pgx.CollectRows(rows, pgx.RowTo[uuid.UUID])
		if err != nil || len(ids) == 0 {
			return err
		}
		var inactive []uuid.UUID
		if err := s.RPC.Post(ctx, "/internal/push/inactive", map[string]any{"sessions": ids, "client": client}, &inactive); err != nil {
			return err
		}
		// Delete only session IDs from our request, even on a bad peer response.
		expired := map[uuid.UUID]bool{}
		for _, id := range inactive {
			expired[id] = true
		}
		var removals []uuid.UUID
		for _, id := range ids {
			if expired[id] {
				removals = append(removals, id)
			}
		}
		if len(removals) > 0 {
			_, err = s.DB.Exec(ctx, `WITH deleted AS (DELETE FROM push_devices WHERE channel=$1 AND session_id=ANY($2::uuid[]))
    DELETE FROM `+extra+` WHERE session_id=ANY($2::uuid[])`, channel, removals)
			if err != nil {
				return err
			}
		}
		if len(ids) < page {
			return nil
		}
		cursor = &ids[len(ids)-1]
	}
}

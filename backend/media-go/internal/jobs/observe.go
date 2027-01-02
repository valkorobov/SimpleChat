package jobs

import (
	"context"
	"time"

	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/metric"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/trace"
)

var (
	meter       = otel.Meter("simplechat")
	checks, _   = meter.Int64Counter("simplechat.queue.checks")
	wakes, _    = meter.Int64Counter("simplechat.queue.wakes")
	failures, _ = meter.Int64Counter("simplechat.failures")
	waits, _    = meter.Float64Histogram("simplechat.queue.wait", metric.WithUnit("s"),
		metric.WithExplicitBucketBoundaries(.01, .05, .1, .25, .5, 1, 2, 5, 10, 30, 60))
)

func Failure(ctx context.Context, component string) {
	failures.Add(ctx, 1, metric.WithAttributes(attribute.String("component", component)))
}

func Check(ctx context.Context, queue, result string) {
	checks.Add(ctx, 1, metric.WithAttributes(attribute.String("queue", queue), attribute.String("result", result)))
}

func ObserveWait(ctx context.Context, queue string, duration time.Duration) {
	waits.Record(ctx, max(0, duration.Seconds()), metric.WithAttributes(attribute.String("queue", queue)))
}

// Signal is a one-element coalescing mailbox. Clear it immediately before
// checking the queue, so a commit during the query cannot lose its wakeup.
type Signal chan struct{}

func (s Signal) Clear() {
	select {
	case <-s:
	default:
	}
}

func (s Signal) Notify() {
	select {
	case s <- struct{}{}:
	default:
	}
}

func (s Signal) Wait(ctx context.Context, queue string, delay time.Duration) {
	source := "timer"
	select {
	case <-ctx.Done():
		return
	case <-s:
		source = "signal"
	case <-time.After(delay):
	}
	wakes.Add(ctx, 1, metric.WithAttributes(attribute.String("queue", queue), attribute.String("source", source)))
}

func Parent(ctx context.Context) string {
	carrier := propagation.MapCarrier{}
	propagation.TraceContext{}.Inject(ctx, carrier)
	return carrier["traceparent"]
}

func Start(ctx context.Context, name, source string, kind trace.SpanKind, attrs ...attribute.KeyValue) (context.Context, trace.Span) {
	opts := []trace.SpanStartOption{trace.WithSpanKind(kind), trace.WithAttributes(attrs...)}
	if len(source) == 55 {
		ctx = propagation.TraceContext{}.Extract(ctx, propagation.MapCarrier{"traceparent": source})
		if sc := trace.SpanContextFromContext(ctx); sc.IsValid() {
			opts = append(opts, trace.WithLinks(trace.Link{SpanContext: sc}))
		}
	}
	return otel.Tracer("simplechat").Start(ctx, name, opts...)
}

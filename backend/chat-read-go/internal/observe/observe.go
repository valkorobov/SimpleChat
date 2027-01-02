// Package observe exports only bounded route templates and operation names.
// In particular, do not instrument raw URLs, filenames, headers or SDK errors.
package observe

import (
	"context"
	"errors"
	"math"
	"net/http"
	"os"
	"strconv"
	"strings"
	"time"

	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/exporters/otlp/otlplog/otlploghttp"
	"go.opentelemetry.io/otel/exporters/otlp/otlpmetric/otlpmetrichttp"
	"go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracehttp"
	"go.opentelemetry.io/otel/log"
	"go.opentelemetry.io/otel/metric"
	"go.opentelemetry.io/otel/propagation"
	sdklog "go.opentelemetry.io/otel/sdk/log"
	sdkmetric "go.opentelemetry.io/otel/sdk/metric"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/trace"
)

type Monitor struct {
	traces            *sdktrace.TracerProvider
	logs              *sdklog.LoggerProvider
	meters            *sdkmetric.MeterProvider
	httpDuration      metric.Float64Histogram
	up                metric.Int64Gauge
	failures, retries metric.Int64Counter
}

func New(ctx context.Context) (*Monitor, error) {
	return NewService(ctx, "chat-read")
}

func NewService(ctx context.Context, service string) (*Monitor, error) {
	if os.Getenv("OTEL_EXPORTER_OTLP_ENDPOINT") == "" {
		return nil, nil
	}
	ratio := 1.0
	if raw := os.Getenv("OTEL_TRACES_SAMPLER_ARG"); raw != "" {
		v, err := strconv.ParseFloat(raw, 64)
		if err != nil || math.IsNaN(v) || v < 0 || v > 1 {
			return nil, errors.New("invalid sampling ratio")
		}
		ratio = v
	}
	res := resource.NewSchemaless(attribute.String("service.name", service), attribute.String("service.namespace", "simplechat"))
	te, err := otlptracehttp.New(ctx, otlptracehttp.WithTimeout(2*time.Second))
	if err != nil {
		return nil, err
	}
	le, err := otlploghttp.New(ctx, otlploghttp.WithTimeout(2*time.Second))
	if err != nil {
		te.Shutdown(ctx)
		return nil, err
	}
	me, err := otlpmetrichttp.New(ctx, otlpmetrichttp.WithTimeout(2*time.Second))
	if err != nil {
		te.Shutdown(ctx)
		le.Shutdown(ctx)
		return nil, err
	}
	m := &Monitor{
		traces: sdktrace.NewTracerProvider(sdktrace.WithResource(res), sdktrace.WithSampler(sdktrace.ParentBased(sdktrace.TraceIDRatioBased(ratio))), sdktrace.WithBatcher(te, sdktrace.WithBatchTimeout(time.Second))),
		logs:   sdklog.NewLoggerProvider(sdklog.WithResource(res), sdklog.WithProcessor(sdklog.NewBatchProcessor(le, sdklog.WithExportInterval(time.Second)))),
		meters: sdkmetric.NewMeterProvider(sdkmetric.WithResource(res), sdkmetric.WithReader(sdkmetric.NewPeriodicReader(me, sdkmetric.WithInterval(5*time.Second)))),
	}
	otel.SetTracerProvider(m.traces)
	if service == "notifications" || service == "profile" || service == "realtime" || service == "media" {
		otel.SetMeterProvider(m.meters)
	}
	meter := m.meters.Meter("simplechat")
	m.httpDuration, _ = meter.Float64Histogram("simplechat.http.duration", metric.WithUnit("s"), metric.WithExplicitBucketBoundaries(.005, .01, .025, .05, .1, .25, .5, 1, 2, 3, 5, 10))
	m.retries, _ = meter.Int64Counter("simplechat.retries")
	m.failures, _ = meter.Int64Counter("simplechat.failures")
	m.up, _ = meter.Int64Gauge("simplechat.service.up")
	m.up.Record(ctx, 1)
	m.emit(ctx, "service.started", false)
	return m, nil
}

func (m *Monitor) Close() {
	if m == nil {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	m.up.Record(ctx, 0)
	m.emit(ctx, "service.stopped", false)
	m.meters.Shutdown(ctx)
	m.logs.Shutdown(ctx)
	m.traces.Shutdown(ctx)
}

func (m *Monitor) Retry(dependency string) {
	if m != nil {
		m.retries.Add(context.Background(), 1, metric.WithAttributes(attribute.String("dependency", dependency)))
	}
}

func (m *Monitor) Failure(ctx context.Context, component string) {
	if m == nil {
		return
	}
	// Report a bounded error class. The SDK's raw error may contain a private
	// SQL statement, session details or a request URL.
	var class string
	switch component {
	case "postgres":
		class = "DatabaseError"
	case "http.identity", "http.session", "http.chat", "http.chat-read", "http.calls", "http.presence":
		class = "HTTPError"
	case "redis.listen", "redis.publish":
		class = "RedisError"
	case "kafka.process", "kafka.consume", "kafka.connect", "kafka.commit":
		class = "KafkaError"
	case "calls.activity", "calls.group_push", "notifications.delivery":
		class = "DeliveryError"
	case "profile.reconcile":
		class = "ReconciliationError"
	default:
		component, class = "unknown", "RuntimeError"
	}
	switch ctx.Err() {
	case context.Canceled:
		class = "CancelledError"
	case context.DeadlineExceeded:
		class = "TimeoutError"
	}
	fields := []attribute.KeyValue{attribute.String("component", component), attribute.String("error.type", class)}
	m.failures.Add(ctx, 1, metric.WithAttributes(fields...))
	trace.SpanFromContext(ctx).SetStatus(codes.Error, "")
	m.emit(ctx, "operation.failed", true, fields...)
}

func (m *Monitor) ProfileReconciled(ctx context.Context) {
	if m != nil {
		m.emit(ctx, "profile.reconciled", false)
	}
}

func (m *Monitor) emit(ctx context.Context, name string, failed bool, fields ...attribute.KeyValue) {
	var record log.Record
	record.SetTimestamp(time.Now())
	record.SetBody(attribute.StringValue(name))
	record.SetSeverity(log.SeverityInfo)
	if failed {
		record.SetSeverity(log.SeverityError)
	}
	record.SetSeverityText(record.Severity().String())
	record.AddAttributes(fields...)
	m.logs.Logger("simplechat").Emit(ctx, record)
}

type response struct {
	http.ResponseWriter
	status int
}

func (w *response) Unwrap() http.ResponseWriter { return w.ResponseWriter }
func (w *response) WriteHeader(status int) {
	w.status = status
	w.ResponseWriter.WriteHeader(status)
}

func (m *Monitor) Wrap(next http.Handler) http.Handler {
	if m == nil {
		return next
	}
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/health" {
			next.ServeHTTP(w, r)
			return
		}
		start := time.Now()
		parent := r.Context()
		if strings.HasPrefix(r.URL.Path, "/internal/") {
			parent = propagation.TraceContext{}.Extract(parent, propagation.HeaderCarrier(r.Header))
		}
		ctx, span := m.traces.Tracer("simplechat").Start(parent, "HTTP", trace.WithSpanKind(trace.SpanKindServer))
		defer span.End()
		if span.IsRecording() {
			w.Header().Set("X-Trace-Id", span.SpanContext().TraceID().String())
		}
		r = r.WithContext(ctx)
		out := &response{w, http.StatusOK}
		defer func() {
			_, route, _ := strings.Cut(r.Pattern, " ")
			if route == "" {
				route = "unmatched"
			}
			method := r.Method
			if method != "GET" && method != "POST" && method != "PUT" && method != "DELETE" && method != "PATCH" {
				method = "_OTHER"
			}
			duration := time.Since(start).Seconds()
			attrs := []attribute.KeyValue{attribute.String("http.request.method", method), attribute.String("http.route", route), attribute.Int("http.response.status_code", out.status)}
			span.SetName(method + " " + route)
			span.SetAttributes(attrs...)
			m.httpDuration.Record(ctx, duration, metric.WithAttributes(attrs...))
			failed := out.status >= 500
			if failed {
				span.SetStatus(codes.Error, "")
			}
			if failed || span.IsRecording() {
				m.emit(ctx, "http.request", failed, attribute.String("http.route", route), attribute.String("http.request.method", method), attribute.Int("http.response.status_code", out.status), attribute.Float64("duration_ms", duration*1000))
			}
		}()
		next.ServeHTTP(out, r)
	})
}

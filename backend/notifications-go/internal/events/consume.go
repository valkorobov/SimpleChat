package events

import (
	"context"
	"errors"
	"log"
	"math/rand/v2"
	"os"
	"strings"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/twmb/franz-go/pkg/kgo"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/metric"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/trace"

	"simplechat/notifications/internal/core"
)

var (
	meter          = otel.Meter("simplechat")
	polls, _       = meter.Int64Counter("simplechat.consumer.polls")
	processed, _   = meter.Int64Counter("simplechat.events")
	deadLetters, _ = meter.Int64Counter("simplechat.dead.letters")
	retries, _     = meter.Int64Counter("simplechat.retries")
)

func brokers() ([]string, error) {
	var addrs []string
	for part := range strings.SplitSeq(os.Getenv("SIMPLECHAT_KAFKA_BOOTSTRAP_SERVERS"), ",") {
		addr := strings.TrimSpace(part)
		if addr == "" {
			return nil, errors.New("invalid Kafka servers")
		}
		addrs = append(addrs, addr)
	}
	return addrs, nil
}

func fetchWait() (time.Duration, error) {
	switch os.Getenv("SIMPLECHAT_KAFKA_FETCH_WAIT_MS") {
	case "", "500":
		return 500 * time.Millisecond, nil
	case "1000":
		return time.Second, nil
	case "2000":
		return 2 * time.Second, nil
	default:
		return 0, errors.New("invalid Kafka fetch wait")
	}
}

// Run rejoins from committed offsets after a dependency failure. The range
// assignor also works during a rolling switch with the Python consumer.
func Run(ctx context.Context, s *core.Service) error {
	seeds, err := brokers()
	if err != nil {
		return err
	}
	wait, err := fetchWait()
	if err != nil {
		return err
	}
	opts := []kgo.Opt{
		kgo.SeedBrokers(seeds...), kgo.ConsumerGroup(group), kgo.ConsumeTopics(commands, identity),
		kgo.Balancers(kgo.RangeBalancer()), kgo.FetchMaxWait(wait),
		kgo.ConsumeResetOffset(kgo.NewOffset().AtStart()), kgo.FetchIsolationLevel(kgo.ReadCommitted()),
		kgo.DisableAutoCommit(), kgo.BlockRebalanceOnPoll(),
		// An encrypted letter for a full-sized record must still fit.
		kgo.ProducerBatchMaxBytes(2 << 20), kgo.ProduceRequestTimeout(5 * time.Second),
		kgo.RecordDeliveryTimeout(10 * time.Second),
	}
	delay := time.Second
	for ctx.Err() == nil {
		client, err := kgo.NewClient(opts...)
		if err != nil {
			return errors.New("invalid Kafka configuration")
		}
		c := consumer{service: s, broker: client}
		for ctx.Err() == nil {
			poll, cancel := context.WithTimeout(ctx, time.Second)
			fetches := client.PollRecords(poll, 100)
			cancel()
			if fetches.Empty() && (fetches.Err() == nil || errors.Is(fetches.Err(), context.DeadlineExceeded)) {
				polls.Add(ctx, 1, labels("", "result", "empty"))
				client.AllowRebalance()
				continue
			}
			if fetches.Err() != nil {
				break
			}
			polls.Add(ctx, 1, labels("", "result", "records"))
			var failure error
			fetches.EachPartition(func(p kgo.FetchTopicPartition) {
				if failure == nil && len(p.Records) > 0 {
					failure = c.partition(ctx, p.Records)
					if failure == nil {
						delay = time.Second
					}
				}
			})
			if failure != nil {
				break
			}
			client.AllowRebalance()
		}
		client.CloseAllowingRebalance()
		if ctx.Err() != nil {
			break
		}
		s.Monitor.Failure(ctx, "kafka.process")
		log.Print("Notifications consumer interrupted, retrying")
		if pause(ctx, delay) != nil {
			break
		}
		delay = min(2*delay, 15*time.Second)
	}
	return nil
}

func pause(ctx context.Context, delay time.Duration) error {
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-time.After(delay/2 + rand.N(delay/2)):
		return nil
	}
}

func labels(topic, key, value string) metric.MeasurementOption {
	attrs := []attribute.KeyValue{attribute.String("group", group)}
	if topic != "" {
		attrs = append(attrs, attribute.String("topic", topic))
	}
	if key != "" {
		attrs = append(attrs, attribute.String(key, value))
	}
	return metric.WithAttributes(attrs...)
}

type broker interface {
	CommitRecords(context.Context, ...*kgo.Record) error
	ProduceSync(context.Context, ...*kgo.Record) kgo.ProduceResults
}

type consumer struct {
	service *core.Service
	broker  broker
}

// Commit only the last offset of a fully processed partition fragment.
// Any ambiguous result replays through the transactional inbox.
func (c consumer) partition(ctx context.Context, records []*kgo.Record) error {
	done, err := c.batch(ctx, records)
	if err != nil {
		return err
	}
	if !done {
		for _, r := range records {
			if err := c.deliver(ctx, r); err != nil {
				return err
			}
		}
	}
	call, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	return c.broker.CommitRecords(call, records[len(records)-1])
}

// A bad command must not quarantine neighbouring records. Trace-bearing
// events also need individual spans and distinct traceparents on their jobs.
func (c consumer) batch(ctx context.Context, records []*kgo.Record) (bool, error) {
	if len(records) < 2 || c.service.Monitor != nil {
		return false, nil
	}
	seen := make(map[uuid.UUID]bool, len(records))
	batch := make([]event, len(records))
	for i, r := range records {
		if len(r.Headers) != 0 || r.Topic != commands {
			return false, nil
		}
		e, err := decode(r)
		if err != nil || e.Kind != "push.message" || seen[*e.ID] {
			return false, nil
		}
		batch[i] = e
		seen[*e.ID] = true
	}
	budget, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	if err := schedule(budget, c.service, batch); err != nil {
		if recordError(err) || errors.Is(budget.Err(), context.DeadlineExceeded) {
			return false, nil
		}
		return false, err
	}
	processed.Add(ctx, int64(len(batch)), labels(commands, "operation", "consume"))
	return true, nil
}

// Only known per-record errors may reach quarantine. Connection loss,
// cancellation and unknown database errors always stop this poll.
func recordError(err error) bool {
	if errors.Is(err, invalidTarget) {
		return true
	}
	var pg *pgconn.PgError
	return errors.As(err, &pg) && (strings.HasPrefix(pg.Code, "22") || strings.HasPrefix(pg.Code, "23"))
}

func start(ctx context.Context, name, topic, source string) (context.Context, trace.Span) {
	opts := []trace.SpanStartOption{
		trace.WithSpanKind(trace.SpanKindConsumer),
		trace.WithAttributes(attribute.String("messaging.system", "kafka"),
			attribute.String("messaging.destination.name", topic),
			attribute.String("messaging.consumer.group.name", group)),
	}
	if len(source) == 55 {
		ctx = propagation.TraceContext{}.Extract(ctx, propagation.MapCarrier{"traceparent": source})
		if sc := trace.SpanContextFromContext(ctx); sc.IsValid() {
			opts = append(opts, trace.WithLinks(trace.Link{SpanContext: sc}))
		}
	}
	return otel.Tracer("simplechat").Start(ctx, name, opts...)
}

func parent(ctx context.Context) string {
	carrier := propagation.MapCarrier{}
	propagation.TraceContext{}.Inject(ctx, carrier)
	return carrier["traceparent"]
}

func (c consumer) deliver(ctx context.Context, r *kgo.Record) (err error) {
	var source string
	for _, h := range r.Headers {
		if h.Key == "traceparent" && len(h.Value) == 55 {
			source = string(h.Value)
		}
	}
	ctx, span := start(ctx, "kafka.process", r.Topic, source)
	defer func() {
		if err != nil {
			span.SetStatus(codes.Error, "")
		}
		span.End()
	}()
	e, err := decode(r)
	if err != nil {
		return c.quarantine(ctx, r, 1, "invalid_record")
	}
	backoff := [...]time.Duration{250 * time.Millisecond, time.Second}
	for attempt := 1; ; attempt++ {
		call, cancel := context.WithTimeout(ctx, 10*time.Second)
		err = accept(call, c.service, e)
		cancel()
		if err == nil {
			processed.Add(ctx, 1, labels(r.Topic, "operation", "consume"))
			return nil
		}
		if !recordError(err) {
			return err
		}
		if attempt > len(backoff) {
			return c.quarantine(ctx, r, attempt, "handler_failed")
		}
		retries.Add(ctx, 1, labels(r.Topic, "", ""))
		if err = pause(ctx, backoff[attempt-1]); err != nil {
			return err
		}
	}
}

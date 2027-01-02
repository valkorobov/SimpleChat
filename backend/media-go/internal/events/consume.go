package events

import (
	"context"
	"errors"
	"log"
	"math/rand/v2"
	"os"
	"strings"
	"sync"
	"time"

	"github.com/jackc/pgx/v5/pgconn"
	"github.com/twmb/franz-go/pkg/kgo"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/metric"
	"go.opentelemetry.io/otel/trace"

	"simplechat/media/internal/jobs"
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
func Run(ctx context.Context, s *Service) error {
	seeds, err := brokers()
	if err != nil {
		return err
	}
	wait, err := fetchWait()
	if err != nil {
		return err
	}
	// Python Chat and the Python DLQ reader do not install snappy or zstd.
	pub, err := kgo.NewClient(kgo.SeedBrokers(seeds...), kgo.ProducerBatchCompression(kgo.NoCompression()), kgo.ProduceRequestTimeout(5*time.Second),
		kgo.RecordDeliveryTimeout(10*time.Second), kgo.ProducerLinger(0))
	if err != nil {
		return errors.New("invalid Kafka producer configuration")
	}
	defer pub.Close()
	s.ready = make(jobs.Signal, 1)
	s.published = make(jobs.Signal, 1)
	queue := s.queue()
	var workers sync.WaitGroup
	ctx, cancel := context.WithCancel(ctx)
	workers.Go(func() { queue.Run(ctx) })
	workers.Go(func() { publish(ctx, queue, pub) })
	defer workers.Wait()
	defer cancel()
	unregister := observeOutbox(queue.DB)
	defer unregister()
	opts := []kgo.Opt{
		kgo.SeedBrokers(seeds...), kgo.ProducerBatchCompression(kgo.NoCompression()), kgo.ConsumerGroup(group), kgo.ConsumeTopics(commands),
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
		jobs.Failure(ctx, "kafka.process")
		log.Print("Media consumer interrupted, retrying")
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
	service *Service
	broker  broker
}

// Commit only the last offset of a fully processed partition fragment.
// Any ambiguous result replays through the transactional inbox.
func (c consumer) partition(ctx context.Context, records []*kgo.Record) error {
	for _, r := range records {
		if err := c.deliver(ctx, r); err != nil {
			return err
		}
	}
	call, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	return c.broker.CommitRecords(call, records[len(records)-1])
}

// Only known per-record errors may reach quarantine. Connection loss,
// cancellation and unknown database errors always stop this poll.
func recordError(err error) bool {
	if errors.Is(err, jobs.ErrCommand) {
		return true
	}
	var pg *pgconn.PgError
	return errors.As(err, &pg) && (strings.HasPrefix(pg.Code, "22") || strings.HasPrefix(pg.Code, "23"))
}

func start(ctx context.Context, name, topic, source string) (context.Context, trace.Span) {
	return jobs.Start(ctx, name, source, trace.SpanKindConsumer,
		attribute.String("messaging.system", "kafka"),
		attribute.String("messaging.destination.name", topic),
		attribute.String("messaging.consumer.group.name", group))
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

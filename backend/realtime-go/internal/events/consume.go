// Package events forwards the two v1 Kafka streams to Realtime's Redis channel.
// Repeated hints are safe: only authenticated HTTP reads advance a client cursor.
package events

import (
	"context"
	"encoding/hex"
	"encoding/json"
	jsonv2 "encoding/json/v2"
	"errors"
	"log"
	"math/rand/v2"
	"os"
	"strconv"
	"strings"
	"sync/atomic"
	"time"

	"github.com/google/uuid"
	"github.com/twmb/franz-go/pkg/kgo"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/metric"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/trace"
)

const (
	group    = "realtime.v1"
	chat     = "chat.events.v1"
	identity = "identity.events.v1"
)

var (
	invalidRecord   = errors.New("invalid or misrouted v1 event")
	invalidSequence = errors.New("invalid chat sequence")
	meter           = otel.Meter("simplechat")
	polls, _        = meter.Int64Counter("simplechat.consumer.polls")
	processed, _    = meter.Int64Counter("simplechat.events")
	deadLetters, _  = meter.Int64Counter("simplechat.dead.letters")
	retries, _      = meter.Int64Counter("simplechat.retries")
	failures, _     = meter.Int64Counter("simplechat.failures")
)

type event struct {
	ID      *uuid.UUID                 `json:"event_id"`
	Topic   string                     `json:"topic"`
	Key     *uuid.UUID                 `json:"key"`
	Kind    string                     `json:"kind"`
	Payload map[string]json.RawMessage `json:"payload"`
	Created *time.Time                 `json:"created_at"`
}

func decode(record *kgo.Record) (event, error) {
	var e event
	if jsonv2.Unmarshal(record.Value, &e) != nil || e.ID == nil || e.Key == nil ||
		e.Created == nil || e.Payload == nil || e.Topic != record.Topic || e.Key.String() != string(record.Key) {
		return event{}, invalidRecord
	}
	switch e.Topic {
	case chat:
		if e.Kind == "chat.changed" || e.Kind == "user.changed" {
			return e, nil
		}
	case identity:
		if e.Kind == "profile.changed" || e.Kind == "user.changed" || e.Kind == "session.revoked" {
			return e, nil
		}
	}
	return event{}, invalidRecord
}

func (c *Consumer) forward(ctx context.Context, e event) error {
	var payload string
	switch e.Kind {
	case "chat.changed":
		var seq int64
		if json.Unmarshal(e.Payload["seq"], &seq) != nil || seq < 1 {
			return invalidSequence
		}
		payload = e.Key.String() + ":" + strconv.FormatInt(seq, 10)
	case "profile.changed":
		// Registration (version 1) and non-integer versions produce no hint.
		version := e.Payload["profile_version"]
		if len(version) == 0 || len(version) == 1 && version[0] <= '1' {
			return nil
		}
		for _, b := range version {
			if b < '0' || b > '9' {
				return nil
			}
		}
		fallthrough
	default:
		payload = "user:" + e.Key.String()
	}
	ctx, span := otel.Tracer("simplechat").Start(ctx, "redis.publish", trace.WithSpanKind(trace.SpanKindProducer))
	defer span.End()
	if source := parent(ctx); source != "" {
		payload += "|" + source
	}
	if err := c.publish(ctx, []byte(payload)); err != nil {
		span.SetStatus(codes.Error, "")
		return err
	}
	return nil
}

type Consumer struct {
	seeds    []string
	wait     time.Duration
	key      []byte
	publish  func(context.Context, []byte) error
	ready    atomic.Bool
	lifetime context.Context
	close    context.CancelFunc
}

func New(brokers []string, dlqKey string, publish func(context.Context, []byte) error) (*Consumer, error) {
	key, err := hex.DecodeString(dlqKey)
	if err != nil || len(key) != 32 {
		return nil, errors.New("invalid Realtime DLQ key")
	}
	if len(brokers) == 0 || publish == nil {
		return nil, errors.New("incomplete Realtime configuration")
	}
	seeds := make([]string, len(brokers))
	for i, broker := range brokers {
		seeds[i] = strings.TrimSpace(broker)
		if seeds[i] == "" {
			return nil, errors.New("invalid Kafka server")
		}
	}
	var wait time.Duration
	switch os.Getenv("SIMPLECHAT_KAFKA_FETCH_WAIT_MS") {
	case "", "500":
		wait = 500 * time.Millisecond
	case "1000":
		wait = time.Second
	case "2000":
		wait = 2 * time.Second
	default:
		return nil, errors.New("invalid Kafka fetch wait")
	}
	ctx, cancel := context.WithCancel(context.Background())
	return &Consumer{seeds: seeds, wait: wait, key: key, publish: publish, lifetime: ctx, close: cancel}, nil
}

func (c *Consumer) Close()      { c.close() }
func (c *Consumer) Ready() bool { return c.ready.Load() }

func (c *Consumer) Run(ctx context.Context) error {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	stop := context.AfterFunc(c.lifetime, cancel)
	defer stop()
	revoke := func(context.Context, *kgo.Client, map[string][]int32) { c.ready.Store(false) }
	opts := []kgo.Opt{
		kgo.SeedBrokers(c.seeds...), kgo.ConsumerGroup(group), kgo.ConsumeTopics(chat, identity),
		// Range interoperates with the existing aiokafka group during a rollout.
		kgo.Balancers(kgo.RangeBalancer()), kgo.FetchMaxWait(c.wait),
		kgo.ConsumeResetOffset(kgo.NewOffset().AtStart()), kgo.FetchIsolationLevel(kgo.ReadCommitted()),
		kgo.DisableAutoCommit(), kgo.BlockRebalanceOnPoll(),
		kgo.OnPartitionsAssigned(func(context.Context, *kgo.Client, map[string][]int32) { c.ready.Store(true) }),
		kgo.OnPartitionsRevoked(revoke), kgo.OnPartitionsLost(revoke),
		kgo.ProducerBatchMaxBytes(2 << 20), kgo.ProduceRequestTimeout(5 * time.Second),
		kgo.RecordDeliveryTimeout(10 * time.Second),
	}
	delay := time.Second
	for ctx.Err() == nil {
		client, err := kgo.NewClient(opts...)
		if err != nil {
			return errors.New("invalid Kafka configuration")
		}
		for ctx.Err() == nil {
			poll, cancelPoll := context.WithTimeout(ctx, time.Second)
			fetches := client.PollRecords(poll, 100)
			cancelPoll()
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
					failure = c.partition(ctx, client, p.Records)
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
		c.ready.Store(false)
		if ctx.Err() != nil {
			break
		}
		failures.Add(ctx, 1, metric.WithAttributes(attribute.String("component", "kafka.process"), attribute.String("error.type", "Unavailable")))
		log.Print("Realtime consumer interrupted, retrying")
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

// Kafka may skip offsets (aborted transactions). Process each fetched partition
// in order and commit the last record only after every publish or DLQ ack.
func (c *Consumer) partition(ctx context.Context, b broker, records []*kgo.Record) error {
	for _, r := range records {
		if err := ctx.Err(); err != nil {
			return err
		}
		if err := c.deliver(ctx, b, r); err != nil {
			return err
		}
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	call, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	return b.CommitRecords(call, records[len(records)-1])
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

func (c *Consumer) deliver(ctx context.Context, b broker, r *kgo.Record) (err error) {
	var source string
	for _, h := range r.Headers {
		if h.Key == "traceparent" {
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
		return c.quarantine(ctx, b, r, 1, "invalid_record")
	}
	backoff := [...]time.Duration{250 * time.Millisecond, time.Second}
	for attempt := 1; ; attempt++ {
		call, cancel := context.WithTimeout(ctx, 10*time.Second)
		err = c.forward(call, e)
		cancel()
		if err == nil {
			processed.Add(ctx, 1, labels(r.Topic, "operation", "consume"))
			return nil
		}
		// Only a malformed record belongs in quarantine. A Redis outage,
		// timeout or cancellation leaves the whole fragment uncommitted.
		if !errors.Is(err, invalidSequence) {
			return err
		}
		if attempt > len(backoff) {
			return c.quarantine(ctx, b, r, attempt, "handler_failed")
		}
		retries.Add(ctx, 1, labels(r.Topic, "", ""))
		if err = pause(ctx, backoff[attempt-1]); err != nil {
			return err
		}
	}
}

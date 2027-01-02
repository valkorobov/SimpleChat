package server

import (
	"context"
	"errors"
	"net"
	"strings"
	"time"

	"github.com/redis/go-redis/v9"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/trace"
)

const defaultChannel = "simplechat_chat_changes"

type subscription interface {
	ReceiveTimeout(context.Context, time.Duration) (any, error)
	Ping(context.Context, ...string) error
}

func (s *Server) publish(ctx context.Context, payload []byte) error {
	return s.redis.Publish(ctx, s.cfg.channel, payload).Err()
}

func (s *Server) receive(ctx context.Context, bus subscription) error {
	msg, err := bus.ReceiveTimeout(ctx, 5*time.Second)
	ack, ok := msg.(*redis.Subscription)
	if err != nil || !ok || ack.Channel != s.cfg.channel || ack.Kind != "subscribe" {
		return resync
	}
	s.hub.available()
	defer s.hub.interrupt()
	for ctx.Err() == nil {
		msg, err = bus.ReceiveTimeout(ctx, 5*time.Second)
		var netErr net.Error
		if errors.As(err, &netErr) && netErr.Timeout() && ctx.Err() == nil {
			if err = bus.Ping(ctx); err != nil {
				return err
			}
			msg, err = bus.ReceiveTimeout(ctx, 3*time.Second)
		}
		if err != nil {
			return err
		}
		switch frame := msg.(type) {
		case *redis.Pong:
		case *redis.Message:
			if frame.Channel != s.cfg.channel {
				return resync
			}
			payload, parent, _ := strings.Cut(frame.Payload, "|")
			if s.mon == nil {
				s.hub.dispatch(payload, trace.SpanContext{})
			} else {
				upstream := propagation.TraceContext{}.Extract(ctx, propagation.MapCarrier{"traceparent": parent})
				received, span := otel.Tracer("simplechat").Start(upstream, "redis.receive", trace.WithSpanKind(trace.SpanKindConsumer))
				s.hub.dispatch(payload, trace.SpanContextFromContext(received))
				span.End()
			}
		default:
			// Even a transparent resubscribe can have lost a broadcast.
			return resync
		}
	}
	return ctx.Err()
}

func (s *Server) listen(ctx context.Context) {
	delay := time.Second
	for ctx.Err() == nil {
		bus := s.redis.Subscribe(ctx, s.cfg.channel)
		stop := context.AfterFunc(ctx, func() { bus.Close() })
		started := time.Now()
		s.receive(ctx, bus)
		stop()
		bus.Close()
		if ctx.Err() != nil {
			return
		}
		s.mon.Failure(ctx, "redis.listen")
		if time.Since(started) > 5*time.Second {
			delay = time.Second
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(delay):
		}
		delay = min(delay*2, 30*time.Second)
	}
}

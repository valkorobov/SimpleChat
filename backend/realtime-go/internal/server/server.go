// Package server implements the existing Realtime v1 protocol. Postgres stays
// with the account, chat and presence owners.
package server

import (
	"context"
	"io"
	"net/http"
	"sync"
	"time"

	"github.com/redis/go-redis/v9"
	"simplechat/chat-read/shared"
	"simplechat/realtime/internal/events"
)

type Server struct {
	ctx              context.Context
	stop             context.CancelFunc
	cfg              Config
	mon              *shared.Monitor
	hub              *hub
	rpc              *rpc
	redis            *redis.Client
	consumer         *events.Consumer
	mu               sync.Mutex
	closed           bool
	sockets, workers sync.WaitGroup
}

func New(parent context.Context, cfg Config, mon *shared.Monitor) (*Server, error) {
	s := &Server{cfg: cfg, mon: mon}
	consumer, err := events.New(cfg.Brokers, cfg.DLQKey, s.publish)
	if err != nil {
		return nil, err
	}
	s.consumer = consumer
	s.ctx, s.stop = context.WithCancel(parent)
	opt := *cfg.Redis
	opt.Protocol = 2
	opt.DialTimeout = 2 * time.Second
	opt.ReadTimeout = 3 * time.Second
	opt.WriteTimeout = 3 * time.Second
	opt.ContextTimeoutEnabled = true
	opt.MaxRetries = -1
	opt.DialerRetries = 1
	s.redis = redis.NewClient(&opt)
	m := instruments()
	m.up.Record(s.ctx, 0)
	s.rpc = newRPC(cfg, mon, m)
	s.hub = newHub(m)
	return s, nil
}

func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /health", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Cache-Control", "no-store")
		if !s.hub.up.Load() {
			w.WriteHeader(http.StatusServiceUnavailable)
			io.WriteString(w, `{"code":"realtime_unavailable"}`)
			return
		}
		io.WriteString(w, `{"service":"realtime"}`)
	})
	// Upgrading requires the original http.Hijacker. Never wrap the WebSocket
	// in HTTP access logging or forward untrusted client trace headers.
	mux.HandleFunc("GET /v1/events", s.events)
	if s.cfg.access != nil {
		mux.Handle("GET /internal/access-stats", s.cfg.access)
	}
	if s.cfg.stats != nil && !s.cfg.accessOnly {
		mux.HandleFunc("GET /internal/stats", s.cfg.stats.serve(s.cfg.identity.key))
	}
	return mux
}

func (s *Server) Replay(args []string, out io.Writer) error {
	return s.consumer.Replay(s.ctx, args, out)
}

func (s *Server) Run() error {
	srv := &http.Server{Addr: s.cfg.Address, Handler: s.Handler(), ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 10 * time.Second, IdleTimeout: 60 * time.Second, WriteTimeout: 10 * time.Second}
	results := make(chan error, 2)
	s.workers.Go(func() { s.listen(s.ctx) })
	s.workers.Go(func() { s.cfg.calls.poll(s.ctx, s.mon) })
	s.workers.Go(func() { results <- s.consumer.Run(s.ctx) })
	s.workers.Go(func() { results <- srv.ListenAndServe() })
	var err error
	select {
	case <-s.ctx.Done():
	case err = <-results:
	}
	s.stop()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if srv.Shutdown(ctx) != nil {
		srv.Close()
	}
	return err
}

func (s *Server) Close() {
	s.mu.Lock()
	s.closed = true
	s.mu.Unlock()
	s.stop()
	s.consumer.Close()
	s.workers.Wait()
	// HTTP Shutdown excludes hijacked sockets. Wait for typing stops and
	// in-flight presence renewals/disconnects before closing their transports.
	s.sockets.Wait()
	s.rpc.close()
	s.redis.Close()
}

package main

import (
	"context"
	"errors"
	"log"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"simplechat/chat-read/shared"
	"simplechat/presence/internal/core"
)

func main() {
	if len(os.Args) == 2 && os.Args[1] == "-healthcheck" {
		c := http.Client{Timeout: 2 * time.Second}
		r, err := c.Get("http://127.0.0.1:8000/health")
		if err != nil || r.StatusCode != 200 {
			os.Exit(1)
		}
		r.Body.Close()
		return
	}
	if err := run(); err != nil {
		log.Fatal(err)
	}
}

func run() error {
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	if len(os.Args) == 2 && os.Args[1] == "-check-access" {
		return core.CheckAccess(ctx)
	}
	monitor, err := shared.NewPresenceMonitor(ctx)
	if err != nil {
		return errors.New("cannot start telemetry")
	}
	defer monitor.Close()
	startup, stop := context.WithTimeout(ctx, 10*time.Second)
	s, err := core.New(startup, monitor)
	stop()
	if err != nil {
		return err
	}
	defer s.Close()
	addr := os.Getenv("SIMPLECHAT_PRESENCE_LISTEN")
	if addr == "" {
		addr = ":8000"
	}
	srv := &http.Server{Addr: addr, Handler: s.Handler(), ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout: 10 * time.Second, WriteTimeout: 30 * time.Second, IdleTimeout: 60 * time.Second}
	stopped := make(chan struct{})
	go func() { defer close(stopped); s.Cleanup(ctx) }()
	failed := make(chan error, 1)
	go func() { failed <- srv.ListenAndServe() }()
	select {
	case <-ctx.Done():
	case err = <-failed:
		cancel()
	}
	// Drain in-flight writes before releasing the pools.
	shutdown, done := context.WithTimeout(context.Background(), 8*time.Second)
	defer done()
	if e := srv.Shutdown(shutdown); e != nil {
		srv.Close()
		err = e
	}
	<-stopped
	return err
}

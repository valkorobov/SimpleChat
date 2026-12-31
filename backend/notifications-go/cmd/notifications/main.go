package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"sync"
	"syscall"
	"time"

	"simplechat/chat-read/shared"
	"simplechat/notifications/internal/calls"
	"simplechat/notifications/internal/core"
	"simplechat/notifications/internal/events"
	"simplechat/notifications/internal/registration"
	"simplechat/notifications/internal/worker"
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
	if err := run(os.Args[1:]); err != nil {
		log.Fatal(err)
	}
}

func run(args []string) error {
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	var monitor *shared.Monitor
	if len(args) == 0 {
		m, err := shared.NewNotificationsMonitor(ctx)
		if err != nil {
			return errors.New("cannot start telemetry")
		}
		monitor = m
		defer monitor.Close()
	}
	startup, stop := context.WithTimeout(ctx, 10*time.Second)
	s, err := core.New(startup, monitor)
	stop()
	if err != nil {
		return err
	}
	defer s.Close()
	if len(args) > 0 {
		if args[0] != "dlq" {
			return errors.New("expected dlq show or replay")
		}
		cmd, done := context.WithTimeout(ctx, 30*time.Second)
		defer done()
		if err := events.Replay(cmd, s, args[1:], os.Stdout); err != nil {
			return errors.New("cannot inspect or replay Notifications DLQ record")
		}
		return nil
	}

	mux := http.NewServeMux()
	registration.Register(mux, s)
	drain := calls.Register(ctx, mux, s)
	addr := os.Getenv("SIMPLECHAT_NOTIFICATIONS_LISTEN")
	if addr == "" {
		addr = ":8000"
	}
	srv := &http.Server{Addr: addr, Handler: s.Handler(mux), ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 10 * time.Second,
		WriteTimeout: 30 * time.Second, IdleTimeout: 60 * time.Second, BaseContext: func(net.Listener) context.Context { return ctx }}
	listener, err := net.Listen("tcp", addr)
	if err != nil {
		return fmt.Errorf("cannot listen for Notifications requests: %w", err)
	}
	var processes sync.WaitGroup
	failed := make(chan error, 2)
	processes.Go(func() { failed <- events.Run(ctx, s) })
	processes.Go(func() { worker.Run(ctx, s) })
	processes.Go(func() { failed <- srv.Serve(listener) })
	select {
	case <-ctx.Done():
	case err = <-failed:
		if err != nil {
			err = errors.New("Notifications process interrupted")
		}
	}
	cancel()
	shutdown, done := context.WithTimeout(context.Background(), 8*time.Second)
	defer done()
	if e := srv.Shutdown(shutdown); e != nil {
		srv.Close()
		err = e
	}
	drain()
	processes.Wait()
	return err
}

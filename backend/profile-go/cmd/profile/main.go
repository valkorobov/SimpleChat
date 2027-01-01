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
	"simplechat/profile/internal/core"
	"simplechat/profile/internal/events"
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

func serviceForCommand(ctx context.Context, monitor *shared.Monitor, args []string) (*core.Service, error) {
	// Reading a quarantined record must remain possible during a database outage.
	if len(args) >= 2 && args[0] == "dlq" && args[1] == "show" {
		key, err := core.DLQKey()
		if err != nil {
			return nil, err
		}
		return &core.Service{DLQKey: key}, nil
	}
	return core.New(ctx, monitor)
}

func run(args []string) error {
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	var monitor *shared.Monitor
	if len(args) == 0 {
		m, err := shared.NewProfileMonitor(ctx)
		if err != nil {
			return errors.New("cannot start telemetry")
		}
		monitor = m
		defer monitor.Close()
	}
	startup, stop := context.WithTimeout(ctx, 10*time.Second)
	s, err := serviceForCommand(startup, monitor, args)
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
			return errors.New("cannot inspect or replay Profile DLQ record")
		}
		return nil
	}

	addr := os.Getenv("SIMPLECHAT_PROFILE_LISTEN")
	if addr == "" {
		addr = ":8000"
	}
	srv := &http.Server{Addr: addr, Handler: s.Handler(), ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 10 * time.Second,
		WriteTimeout: 30 * time.Second, IdleTimeout: 60 * time.Second, BaseContext: func(net.Listener) context.Context { return ctx }}
	listener, err := net.Listen("tcp", addr)
	if err != nil {
		return fmt.Errorf("cannot listen for Profile requests: %w", err)
	}
	var processes sync.WaitGroup
	failed := make(chan error, 2)
	processes.Go(func() { failed <- events.Run(ctx, s) })
	processes.Go(func() { failed <- srv.Serve(listener) })
	select {
	case <-ctx.Done():
	case err = <-failed:
		if err != nil {
			err = errors.New("Profile process interrupted")
		}
	}
	cancel()
	shutdown, done := context.WithTimeout(context.Background(), 8*time.Second)
	defer done()
	if e := srv.Shutdown(shutdown); e != nil {
		srv.Close()
		err = e
	}
	processes.Wait()
	return err
}

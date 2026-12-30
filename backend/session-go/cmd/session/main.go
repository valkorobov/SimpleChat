package main

import (
	"context"
	"errors"
	"flag"
	"log"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"simplechat/chat-read/shared"
	"simplechat/session/internal/server"
)

func main() {
	check := flag.Bool("healthcheck", false, "check the running service")
	flag.Parse()
	if *check {
		client := http.Client{Timeout: 2 * time.Second}
		resp, err := client.Get("http://127.0.0.1:8000/health")
		if err != nil || resp.StatusCode != http.StatusOK {
			os.Exit(1)
		}
		resp.Body.Close()
		return
	}
	if err := run(); err != nil {
		log.Fatal(err)
	}
}

func run() error {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	monitor, err := shared.NewSessionMonitor(ctx)
	if err != nil {
		return errors.New("cannot start telemetry")
	}
	defer monitor.Close()
	startup, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	api, err := server.New(startup, monitor)
	if err != nil {
		return err
	}
	defer api.Close()
	addr := os.Getenv("SIMPLECHAT_SESSION_LISTEN")
	if addr == "" {
		addr = ":8000"
	}
	srv := &http.Server{Addr: addr, Handler: api.Handler(), ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 5 * time.Second, WriteTimeout: 8 * time.Second, IdleTimeout: 60 * time.Second}
	done := make(chan error, 1)
	go func() { done <- srv.ListenAndServe() }()
	select {
	case <-ctx.Done():
		drain, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		return srv.Shutdown(drain)
	case err := <-done:
		return err
	}
}

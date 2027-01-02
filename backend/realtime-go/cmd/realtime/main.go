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
	"simplechat/realtime/internal/server"
)

func main() {
	if len(os.Args) == 2 && os.Args[1] == "-healthcheck" {
		c := http.Client{Timeout: 2 * time.Second}
		resp, err := c.Get("http://127.0.0.1:8000/health")
		if err != nil || resp.StatusCode != 200 {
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
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	cfg, err := server.ConfigFromEnv()
	if err != nil {
		return err
	}
	var mon *shared.Monitor
	if len(os.Args) == 1 {
		mon, err = shared.NewRealtimeMonitor(ctx)
		if err != nil {
			return errors.New("cannot start telemetry")
		}
		defer mon.Close()
	}
	s, err := server.New(ctx, cfg, mon)
	if err != nil {
		return err
	}
	defer s.Close()
	if len(os.Args) > 1 {
		switch os.Args[1] {
		case "-check-config":
			return nil
		case "-check-active":
			return server.CheckActive(ctx, cfg)
		case "-check-access":
			return server.CheckAccess(ctx, cfg)
		case "dlq":
			return s.Replay(os.Args[2:], os.Stdout)
		default:
			return errors.New("unknown command")
		}
	}
	return s.Run()
}

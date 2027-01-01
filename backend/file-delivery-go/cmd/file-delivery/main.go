package main

import (
	"context"
	"errors"
	"log"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"syscall"
	"time"

	"simplechat/file-delivery/internal/delivery"
	"simplechat/file-delivery/internal/observe"
	"simplechat/file-delivery/internal/upstream"
)

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if err := run(ctx); err != nil {
		log.Print(err)
		os.Exit(1)
	}
}

func setting(key, fallback string) string {
	if v, ok := os.LookupEnv("SIMPLECHAT_" + key); ok {
		return v
	}
	return fallback
}

func run(ctx context.Context) error {
	origin := setting("WEB_ORIGIN", "https://localhost")
	u, err := url.Parse(origin)
	if err != nil || u.Hostname() == "" || origin != "https://"+u.Host {
		return errors.New("invalid SIMPLECHAT_WEB_ORIGIN")
	}
	monitor, err := observe.New(ctx)
	if err != nil {
		return errors.New("cannot configure telemetry")
	}
	defer monitor.Close()
	resolver, err := upstream.NewResolver(
		setting("IDENTITY_URL", "http://identity:8000"), setting("CHAT_URL", "http://chat:8000"),
		setting("FILES_IDENTITY_RPC_KEY", ""), setting("FILES_RPC_KEY", ""), monitor.Retry, monitor.Failure,
	)
	if err != nil {
		return err
	}
	defer resolver.Close()
	store, err := upstream.NewStore(setting("S3_ENDPOINT", ""), setting("S3_BUCKET", "simplechat-media"), setting("S3_ACCESS_KEY", ""), setting("S3_SECRET_KEY", ""))
	if err != nil {
		return err
	}
	defer store.Close()

	handler := delivery.New(origin, resolver, store, monitor.Failure)
	if setting("VOICE_TRANSCRIPTION", "0") == "1" {
		key := setting("TRANSCRIPTION_FILES_RPC_KEY", "")
		resolve, err := resolver.Transcription(key, setting("TRANSCRIPTION_RESOLVE_RPC_KEY", ""))
		if err != nil {
			return err
		}
		handler.EnableTranscription(key, resolve)
	}
	server := &http.Server{
		Addr:              ":8000",
		Handler:           monitor.Wrap(handler),
		ReadTimeout:       10 * time.Second,
		ReadHeaderTimeout: 5 * time.Second,
		IdleTimeout:       60 * time.Second,
		MaxHeaderBytes:    64 << 10,
	}
	stopped := make(chan error, 1)
	go func() { stopped <- server.ListenAndServe() }()
	select {
	case err := <-stopped:
		return err
	case <-ctx.Done():
		// In-flight downloads retain their request contexts while we drain.
		grace, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()
		if err := server.Shutdown(grace); err != nil {
			server.Close()
			return err
		}
		return nil
	}
}

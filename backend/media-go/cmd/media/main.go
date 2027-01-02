// Media is a background worker. Its only HTTP endpoint is the DB health probe.
package main

import (
	"context"
	"encoding/hex"
	"errors"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
	"golang.org/x/sync/errgroup"

	"simplechat/chat-read/shared"
	"simplechat/media/internal/events"
	"simplechat/media/internal/worker"
)

func main() {
	if len(os.Args) == 2 && os.Args[1] == "-healthcheck" {
		c := http.Client{Timeout: 2 * time.Second, Transport: &http.Transport{}}
		r, err := c.Get("http://127.0.0.1:8000/health")
		if err != nil || r.StatusCode != http.StatusOK {
			os.Exit(1)
		}
		r.Body.Close()
		return
	}
	if err := run(os.Args[1:]); err != nil {
		log.Fatal(err)
	}
}

func database(ctx context.Context) (*pgxpool.Pool, error) {
	cfg, err := pgxpool.ParseConfig(os.Getenv("SIMPLECHAT_DATABASE_URL"))
	if err != nil || cfg.ConnConfig.User != "sc_media" || cfg.ConnConfig.Database != "media_db" {
		return nil, errors.New("invalid Media database configuration")
	}
	cfg.MaxConns = 15
	cfg.MaxConnIdleTime = 5 * time.Minute
	cfg.AfterConnect = func(ctx context.Context, c *pgx.Conn) error {
		var ok bool
		if err := c.QueryRow(ctx, `SELECT current_user='sc_media' AND current_database()='media_db'
  AND current_setting('simplechat.service',true)='media'`).Scan(&ok); err != nil || !ok {
			return errors.New("invalid Media database role")
		}
		return nil
	}
	db, err := pgxpool.NewWithConfig(ctx, cfg)
	if err != nil {
		return nil, errors.New("cannot configure Media database")
	}
	if db.Ping(ctx) != nil {
		db.Close()
		return nil, errors.New("cannot verify Media database")
	}
	return db, nil
}

func run(args []string) error {
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	key, err := hex.DecodeString(os.Getenv("SIMPLECHAT_DLQ_KEY"))
	if err != nil || len(key) != 32 || os.Getenv("SIMPLECHAT_SERVICE") != "media" {
		return errors.New("invalid Media service or DLQ key")
	}
	s := &events.Service{DLQKey: key}
	if len(args) > 0 && (args[0] != "dlq" || len(args) < 2 || (args[1] != "show" && args[1] != "replay")) {
		return errors.New("expected dlq show or replay")
	}
	if len(args) == 0 || args[1] != "show" {
		startup, stop := context.WithTimeout(ctx, 10*time.Second)
		s.DB, err = database(startup)
		stop()
		if err != nil {
			return err
		}
		defer s.DB.Close()
	}
	if len(args) > 0 {
		cmd, done := context.WithTimeout(ctx, 30*time.Second)
		defer done()
		if err := events.Replay(cmd, s, args[1:], os.Stdout); err != nil {
			return errors.New("cannot inspect or replay Media DLQ record")
		}
		return nil
	}
	m, err := shared.NewMediaMonitor(ctx)
	if err != nil {
		return errors.New("cannot start telemetry")
	}
	defer m.Close()
	w, err := worker.New()
	if err != nil {
		return err
	}
	s.Execute = w.Execute
	mux := http.NewServeMux()
	mux.HandleFunc("GET /health", func(rw http.ResponseWriter, r *http.Request) {
		check, stop := context.WithTimeout(r.Context(), 2*time.Second)
		defer stop()
		if _, err := s.DB.Exec(check, "SELECT 1"); err != nil {
			rw.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		rw.Header().Set("Content-Type", "application/json")
		rw.Write([]byte(`{"service":"media"}`))
	})
	srv := &http.Server{Addr: ":8000", Handler: m.Wrap(mux), ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 10 * time.Second, WriteTimeout: 5 * time.Second, IdleTimeout: 60 * time.Second, BaseContext: func(net.Listener) context.Context { return ctx }}
	group, runctx := errgroup.WithContext(ctx)
	group.Go(func() error {
		defer cancel()
		return events.Run(runctx, s)
	})
	group.Go(func() error {
		defer cancel()
		err := srv.ListenAndServe()
		if errors.Is(err, http.ErrServerClosed) {
			return nil
		}
		return err
	})
	<-ctx.Done()
	stop, done := context.WithTimeout(context.Background(), 5*time.Second)
	defer done()
	if srv.Shutdown(stop) != nil {
		srv.Close()
	}
	if err := group.Wait(); err != nil && !errors.Is(err, context.Canceled) {
		return errors.New("Media worker interrupted")
	}
	return nil
}

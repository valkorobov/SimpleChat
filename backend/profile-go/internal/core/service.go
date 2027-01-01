// Package core serves the public profile directory. Only Identity may decide
// the current owner of a username, even when the local projection is up to date.
package core

import (
	"context"
	"encoding/hex"
	"errors"
	"net/url"
	"os"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"simplechat/chat-read/shared"
)

type Service struct {
	DB          *pgxpool.Pool
	Monitor     *shared.Monitor
	DLQKey      []byte
	RPC         *shared.Resolver
	key         string
	origin      string
	peers       *buckets
	actors      *buckets
	loadTimings bool
}

func setting(name, fallback string) string {
	if v, ok := os.LookupEnv("SIMPLECHAT_" + name); ok {
		return v
	}
	return fallback
}

// NewService configures the public reader independently of the projection.
func NewService(monitor *shared.Monitor) (*Service, error) {
	s := &Service{
		Monitor:     monitor,
		key:         setting("PROFILE_RPC_KEY", ""),
		origin:      setting("WEB_ORIGIN", "https://localhost"),
		loadTimings: setting("LOAD_PROFILE_TIMINGS", "") == "1",
	}
	web, err := url.Parse(s.origin)
	if err != nil || web.Hostname() == "" || web.User != nil || s.origin != "https://"+web.Host {
		return nil, errors.New("invalid Profile web origin")
	}
	if s.peers, err = newBuckets("LOOKUP_PER_MINUTE", 240); err != nil {
		return nil, err
	}
	if s.actors, err = newBuckets("ACCOUNT_LOOKUP_PER_MINUTE", 30); err != nil {
		return nil, err
	}
	identity := setting("IDENTITY_URL", "http://identity:8000")
	if s.RPC, err = shared.NewResolver(identity, s.key, monitor); err != nil {
		return nil, err
	}
	return s, nil
}

func DLQKey() ([]byte, error) {
	if setting("SERVICE", "") != "profile" {
		return nil, errors.New("invalid Profile service")
	}
	dlqKey, err := hex.DecodeString(setting("DLQ_KEY", ""))
	if err != nil || len(dlqKey) != 32 {
		return nil, errors.New("invalid Profile DLQ key")
	}
	return dlqKey, nil
}

func New(ctx context.Context, monitor *shared.Monitor) (*Service, error) {
	dlqKey, err := DLQKey()
	if err != nil {
		return nil, err
	}
	cfg, err := pgxpool.ParseConfig(setting("DATABASE_URL", ""))
	if err != nil || cfg.ConnConfig.User != "sc_profile" || cfg.ConnConfig.Database != "profile_db" {
		return nil, errors.New("invalid Profile database configuration")
	}
	cfg.MaxConns = 15
	cfg.MaxConnIdleTime = 5 * time.Minute
	cfg.AfterConnect = func(ctx context.Context, conn *pgx.Conn) error {
		var ok bool
		if err := conn.QueryRow(ctx, `SELECT current_user='sc_profile' AND current_database()='profile_db'
    AND current_setting('simplechat.service',true)='profile'`).Scan(&ok); err != nil || !ok {
			return errors.New("invalid Profile database role")
		}
		return nil
	}
	s, err := NewService(monitor)
	if err != nil {
		return nil, err
	}
	s.DLQKey = dlqKey
	if s.DB, err = pgxpool.NewWithConfig(ctx, cfg); err != nil || s.DB.Ping(ctx) != nil {
		s.Close()
		return nil, errors.New("cannot verify Profile database")
	}
	return s, nil
}

func (s *Service) Close() {
	if s.RPC != nil {
		s.RPC.Close()
	}
	if s.DB != nil {
		s.DB.Close()
	}
}

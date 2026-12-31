// Package core holds the Notifications process resources. No other service's
// database is accessible here. Visibility decisions always go through RPC.
package core

import (
	"context"
	"crypto/aes"
	"crypto/cipher"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"log"
	"os"
	"strings"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"simplechat/chat-read/shared"
	"simplechat/notifications/internal/push"
)

type Service struct {
	DB          *pgxpool.Pool
	Key         cipher.AEAD
	DLQKey      []byte
	Policy      push.Policy
	APNS        *push.APNS
	Web         *push.Web
	RPC         *Client
	Monitor     *shared.Monitor
	signals     map[string]chan struct{}
	callEnabled bool
	accounts    map[uuid.UUID]bool
}

func (s *Service) Wake(channel string) {
	select {
	case s.signals[channel] <- struct{}{}:
	default:
	}
}

func (s *Service) Ready(channel string) <-chan struct{} { return s.signals[channel] }

func (s *Service) Calls(id uuid.UUID) bool {
	return s.callEnabled && (len(s.accounts) == 0 || s.accounts[id])
}

// Use the same transaction-scoped lock as the Python registration and
// revocation handlers, including before a session has a device row.
func Lock(ctx context.Context, tx pgx.Tx, id uuid.UUID) error {
	_, err := tx.Exec(ctx, "SELECT pg_advisory_xact_lock(1622, hashtext($1))", id.String())
	return err
}

func (s *Service) Seal(plain, aad []byte) []byte {
	nonce := make([]byte, s.Key.NonceSize())
	rand.Read(nonce)
	return s.Key.Seal(nonce, nonce, plain, aad)
}

func (s *Service) Open(sealed, aad []byte) ([]byte, error) {
	n := s.Key.NonceSize()
	if len(sealed) < n+s.Key.Overhead() {
		return nil, errors.New("invalid ciphertext")
	}
	return s.Key.Open(nil, sealed[:n], sealed[n:], aad)
}

func (s *Service) Subscription(id uuid.UUID, sealed []byte) (push.Subscription, error) {
	data, err := s.Open(sealed, append([]byte("web:"), id[:]...))
	if err != nil {
		return push.Subscription{}, err
	}
	return push.DecodeSubscription(data)
}

func setting(key string) string { return os.Getenv("SIMPLECHAT_" + key) }

func New(ctx context.Context, monitor *shared.Monitor) (*Service, error) {
	if setting("SERVICE") != "notifications" {
		return nil, errors.New("invalid Notifications service")
	}
	s := &Service{Monitor: monitor, signals: map[string]chan struct{}{"apns": make(chan struct{}, 1), "web": make(chan struct{}, 1)}}
	key, err := hex.DecodeString(setting("PUSH_KEY"))
	if err != nil || len(key) != 32 {
		return nil, errors.New("invalid Notifications storage key")
	}
	block, err := aes.NewCipher(key)
	if err != nil {
		return nil, err
	}
	if s.Key, err = cipher.NewGCM(block); err != nil {
		return nil, err
	}
	if s.DLQKey, err = hex.DecodeString(setting("DLQ_KEY")); err != nil || len(s.DLQKey) != 32 {
		return nil, errors.New("invalid Notifications DLQ key")
	}
	s.callEnabled = setting("CALLS") == "1" && setting("WEB_CALL_PUSH") == "1"
	s.accounts = make(map[uuid.UUID]bool)
	for part := range strings.SplitSeq(setting("CALLS_ACCOUNTS"), ",") {
		if part = strings.TrimSpace(part); part == "" {
			continue
		}
		id, err := uuid.Parse(part)
		if err != nil {
			s.callEnabled = false
			break
		}
		s.accounts[id] = true
	}
	ready := false
	defer func() {
		if !ready {
			s.Close()
		}
	}()
	if s.RPC, err = NewClient(); err != nil {
		return nil, err
	}
	s.RPC.monitor = monitor
	if s.APNS, err = push.APNSFromEnv(); err != nil {
		return nil, errors.New("invalid APNs configuration")
	}
	if s.Web, err = push.WebFromEnv(); err != nil {
		log.Print("Web Push disabled, invalid configuration")
		s.Web = nil
	}
	s.Policy = s.Web.Policy()
	cfg, err := pgxpool.ParseConfig(setting("DATABASE_URL"))
	if err != nil || cfg.ConnConfig.User != "sc_notifications" || cfg.ConnConfig.Database != "notifications_db" {
		return nil, errors.New("invalid Notifications database configuration")
	}
	cfg.MaxConns = 15
	cfg.MaxConnIdleTime = 5 * time.Minute
	cfg.AfterConnect = func(ctx context.Context, conn *pgx.Conn) error {
		var ok bool
		if err := conn.QueryRow(ctx, `SELECT current_user='sc_notifications' AND current_database()='notifications_db'
    AND current_setting('simplechat.service',true)='notifications'`).Scan(&ok); err != nil || !ok {
			return errors.New("invalid Notifications database role")
		}
		return nil
	}
	if s.DB, err = pgxpool.NewWithConfig(ctx, cfg); err != nil || s.DB.Ping(ctx) != nil {
		return nil, errors.New("cannot verify Notifications database")
	}
	ready = true
	return s, nil
}

func (s *Service) Close() {
	if s.APNS != nil {
		s.APNS.Close()
	}
	if s.Web != nil {
		s.Web.Close()
	}
	if s.RPC != nil {
		s.RPC.Close()
	}
	if s.DB != nil {
		s.DB.Close()
	}
}

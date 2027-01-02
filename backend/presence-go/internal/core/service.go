// Package core maintains presence leases and durable visits. Realtime owns
// socket authentication and Chat determines who may see the resulting state.
package core

import (
	"context"
	"errors"
	"net"
	"net/url"
	"os"
	"regexp"
	"strings"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/redis/go-redis/v9"

	"simplechat/chat-read/shared"
)

const lease = 30 * time.Second
const batchSize = 500

type Service struct {
	db                                     *pgxpool.Pool
	redis                                  *redis.Client
	monitor                                *shared.Monitor
	rpc                                    *shared.Resolver
	access                                 *shared.AccessStats
	chatOwner                              string
	origin, chatURL, chatKey, heartbeatKey string
	prefix, channel                        string
	now                                    func() time.Time
}

func setting(name, fallback string) string {
	if v, ok := os.LookupEnv("SIMPLECHAT_" + name); ok {
		return v
	}
	return fallback
}

var tokenFormat = regexp.MustCompile(`^[!-~]{32,}$`)

func configured(monitor *shared.Monitor) (*Service, error) {
	if setting("SERVICE", "") != "presence" {
		return nil, errors.New("invalid Presence service")
	}
	owner, err := shared.ChatAccessOwner()
	if err != nil {
		return nil, err
	}
	access, err := shared.NewAccessStats("peers")
	if err != nil {
		return nil, err
	}
	s := &Service{
		monitor:      monitor,
		prefix:       defaultPrefix,
		channel:      defaultChannel,
		now:          func() time.Time { return time.Now().UTC().Truncate(time.Microsecond) },
		origin:       setting("WEB_ORIGIN", "https://localhost"),
		access:       access,
		chatOwner:    owner,
		chatURL:      setting("CHAT_URL", "http://chat:8000"),
		chatKey:      setting("PRESENCE_RPC_KEY", ""),
		heartbeatKey: setting("HEARTBEAT_RPC_KEY", ""),
	}
	if owner == "chat-read" {
		s.chatURL = setting("CHAT_READ_URL", "http://chat-read:8000")
		s.chatKey, err = shared.DedicatedKey("CHAT_READ_PRESENCE_RPC_KEY")
		if err != nil {
			return nil, err
		}
	}
	// Each in-process integration cluster has its own Realtime channel and
	// Redis hash slot. The deployed service always uses the shared namespace.
	if prefix := setting("TEST_PRESENCE_PREFIX", ""); prefix != "" {
		host, _, err := net.SplitHostPort(setting("PRESENCE_LISTEN", ""))
		id := strings.TrimSuffix(strings.TrimPrefix(prefix, "test:{"), "}:")
		if err != nil || !net.ParseIP(host).IsLoopback() || !canonical(id) || prefix != "test:{"+id+"}:" {
			return nil, errors.New("invalid Presence test namespace")
		}
		s.prefix, s.channel = prefix, prefix+"channel"
	}
	web, err := url.Parse(s.origin)
	if err != nil || web.Hostname() == "" || web.User != nil || s.origin != "https://"+web.Host {
		return nil, errors.New("invalid Presence web origin")
	}
	chat, err := url.Parse(s.chatURL)
	if err != nil || (chat.Scheme != "http" && chat.Scheme != "https") || chat.Hostname() == "" || chat.User != nil || s.chatURL != chat.Scheme+"://"+chat.Host {
		return nil, errors.New("invalid Chat origin")
	}
	identityKey := setting("PRESENCE_IDENTITY_RPC_KEY", "")
	credentials := []string{s.chatKey, s.heartbeatKey, identityKey}
	if setting("SESSION_OWNER", "identity") == "session" {
		credentials = append(credentials, setting("SESSION_RPC_KEY", ""))
	}
	seen := map[string]bool{}
	for _, key := range credentials {
		if !tokenFormat.MatchString(key) || seen[key] || key == setting("INTERNAL_TOKEN", "") {
			return nil, errors.New("invalid or reused Presence credential")
		}
		seen[key] = true
	}
	s.rpc, err = shared.NewResolver(setting("IDENTITY_URL", "http://identity:8000"), identityKey, monitor)
	if err != nil {
		return nil, err
	}
	return s, nil
}

// CheckAccess verifies just the selected peers endpoint. It never writes a
// visit or changes a lease, and does not require the Presence database.
func CheckAccess(ctx context.Context) error {
	s, err := configured(nil)
	if err != nil {
		return err
	}
	defer s.Close()
	if peers, err := s.peers(ctx, uuid.NewString()); err != nil || len(peers) != 0 {
		return errors.New("peers check failed")
	}
	return nil
}

func New(ctx context.Context, monitor *shared.Monitor) (*Service, error) {
	dsn := setting("DATABASE_URL", "")
	cfg, err := pgxpool.ParseConfig(dsn)
	if !strings.HasPrefix(dsn, "postgresql://") || err != nil || cfg.ConnConfig.User != "sc_realtime" || cfg.ConnConfig.Database != "realtime_db" {
		return nil, errors.New("invalid Presence database configuration")
	}
	cfg.MaxConns = 15
	cfg.MaxConnIdleTime = 5 * time.Minute
	cfg.AfterConnect = func(ctx context.Context, c *pgx.Conn) error {
		var ok bool
		if e := c.QueryRow(ctx, `SELECT current_user='sc_realtime' AND current_database()='realtime_db'
      AND current_setting('simplechat.service',true)='realtime'`).Scan(&ok); e != nil || !ok {
			return errors.New("invalid Presence database role")
		}
		return nil
	}
	opts, err := redis.ParseURL(setting("REDIS_URL", ""))
	if err != nil {
		return nil, errors.New("invalid Presence Redis URL")
	}
	opts.DialTimeout = 2 * time.Second
	opts.ReadTimeout, opts.WriteTimeout = 3*time.Second, 3*time.Second
	opts.MaxRetries = -1 // A failed pipeline may already have modified some leases.
	opts.MaxActiveConns = 32
	opts.ContextTimeoutEnabled = true
	s, err := configured(monitor)
	if err != nil {
		return nil, err
	}
	s.redis = redis.NewClient(opts)
	if s.db, err = pgxpool.NewWithConfig(ctx, cfg); err != nil || s.db.Ping(ctx) != nil {
		s.Close()
		return nil, errors.New("cannot verify Presence database")
	}
	return s, nil
}

func (s *Service) Close() {
	if s.rpc != nil {
		s.rpc.Close()
	}
	if s.redis != nil {
		s.redis.Close()
	}
	if s.db != nil {
		s.db.Close()
	}
}

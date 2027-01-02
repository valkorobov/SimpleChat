package server

import (
	"errors"
	"net"
	"net/url"
	"os"
	"strings"

	"github.com/google/uuid"
	"github.com/redis/go-redis/v9"
)

type Config struct {
	Address, WebOrigin                        string
	Brokers                                   []string
	DLQKey                                    string
	Redis                                     *redis.Options
	channel                                   string
	identity, session, chat, typing, presence target
	groups                                    bool
	calls                                     *calls
	stats                                     stats
}

type target struct{ name, url, key string }

func env(name, fallback string) string {
	if v, ok := os.LookupEnv("SIMPLECHAT_" + name); ok {
		return v
	}
	return fallback
}

func validOrigin(raw string, web bool) bool {
	u, err := url.Parse(raw)
	return err == nil && u.Hostname() != "" && u.User == nil && (u.Scheme == "https" || (!web && u.Scheme == "http")) && raw == u.Scheme+"://"+u.Host
}

func configured(name, key string) target {
	return target{name, env(strings.ToUpper(name)+"_URL", "http://"+name+":8000"), env(key, "")}
}

func validKey(key string) bool {
	if len(key) < 32 {
		return false
	}
	for _, b := range key {
		if b < '!' || b > '~' {
			return false
		}
	}
	return true
}

func ConfigFromEnv() (Config, error) {
	c := Config{
		Address:   env("REALTIME_LISTEN", ":8000"),
		WebOrigin: env("WEB_ORIGIN", "https://localhost"),
		DLQKey:    env("DLQ_KEY", ""),
		Brokers:   strings.Split(env("KAFKA_BOOTSTRAP_SERVERS", ""), ","),
		channel:   defaultChannel,
		identity:  configured("identity", "INTERNAL_TOKEN"),
		session:   configured("session", "SESSION_REALTIME_RPC_KEY"),
		chat:      configured("chat", "INTERNAL_TOKEN"),
		presence:  configured("presence", "HEARTBEAT_RPC_KEY"),
		groups:    env("GROUP_CALLS", "") == "1",
		calls:     callPilot(),
	}
	if !validOrigin(c.WebOrigin, true) {
		return c, errors.New("invalid SIMPLECHAT_WEB_ORIGIN")
	}
	if env("REALTIME_STATS", "") == "1" {
		c.stats = counters()
	}
	opt, err := redis.ParseURL(env("REDIS_URL", ""))
	if err != nil || opt.Network != "tcp" {
		return c, errors.New("invalid Redis configuration")
	}
	c.Redis = opt
	if env("TYPING", "") == "1" {
		c.typing = configured("chat", "TYPING_RPC_KEY")
	}
	// Integration clusters share Redis. Keep their channel isolated with
	// exactly the same loopback-only namespace that Presence accepts.
	if prefix := env("TEST_PRESENCE_PREFIX", ""); prefix != "" {
		host, _, err := net.SplitHostPort(c.Address)
		id, parseErr := uuid.Parse(strings.TrimSuffix(strings.TrimPrefix(prefix, "test:{"), "}:"))
		if err != nil || !net.ParseIP(host).IsLoopback() || parseErr != nil || prefix != "test:{"+id.String()+"}:" {
			return c, errors.New("invalid Realtime test namespace")
		}
		c.channel = prefix + "channel"
	}
	for _, kv := range os.Environ() {
		k, v, _ := strings.Cut(kv, "=")
		if strings.HasPrefix(k, "SIMPLECHAT_") && k != "SIMPLECHAT_SESSION_REALTIME_RPC_KEY" && (strings.HasSuffix(k, "_RPC_KEY") || k == "SIMPLECHAT_INTERNAL_TOKEN") && v == c.session.key {
			return c, errors.New("Session active requires a dedicated credential")
		}
	}
	for _, t := range []target{c.identity, c.session, c.chat, c.typing, c.presence} {
		if t.name != "" && (!validOrigin(t.url, false) || !validKey(t.key)) {
			return c, errors.New("invalid " + t.name + " RPC configuration")
		}
	}
	return c, nil
}

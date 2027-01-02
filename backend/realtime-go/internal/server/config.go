package server

import (
	"errors"
	"maps"
	"net"
	"net/url"
	"os"
	"strings"

	"github.com/google/uuid"
	"github.com/redis/go-redis/v9"
	"simplechat/chat-read/shared"
)

type Config struct {
	Address, WebOrigin                        string
	Brokers                                   []string
	DLQKey                                    string
	Redis                                     *redis.Options
	channel                                   string
	identity, session, chat, typing, presence target
	typingDisabled                            bool
	groups                                    bool
	calls                                     *calls
	stats                                     stats
	access                                    *shared.AccessStats
	accessOnly                                bool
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
	owner, err := shared.ChatAccessOwner()
	if err != nil {
		return Config{}, err
	}
	c := Config{
		Address:        env("REALTIME_LISTEN", ":8000"),
		WebOrigin:      env("WEB_ORIGIN", "https://localhost"),
		DLQKey:         env("DLQ_KEY", ""),
		Brokers:        strings.Split(env("KAFKA_BOOTSTRAP_SERVERS", ""), ","),
		channel:        defaultChannel,
		identity:       configured("identity", "INTERNAL_TOKEN"),
		session:        configured("session", "SESSION_REALTIME_RPC_KEY"),
		chat:           configured("chat", "INTERNAL_TOKEN"),
		presence:       configured("presence", "HEARTBEAT_RPC_KEY"),
		typingDisabled: env("TYPING", "") != "1",
		groups:         env("GROUP_CALLS", "") == "1",
		calls:          callPilot(),
	}
	if !validOrigin(c.WebOrigin, true) {
		return c, errors.New("invalid SIMPLECHAT_WEB_ORIGIN")
	}
	c.access, err = shared.NewAccessStats("readers", "typing_peer")
	if err != nil {
		return c, err
	}
	if env("REALTIME_STATS", "") == "1" || c.access != nil {
		c.stats = counters()
		if c.access != nil {
			// Share the reader batch counters between both load-test endpoints.
			maps.Copy(c.stats, c.access.Counters)
			c.accessOnly = env("REALTIME_STATS", "") != "1"
		}
	}
	opt, err := redis.ParseURL(env("REDIS_URL", ""))
	if err != nil || opt.Network != "tcp" {
		return c, errors.New("invalid Redis configuration")
	}
	c.Redis = opt
	if owner == "chat-read" {
		readers, err := shared.DedicatedKey("CHAT_READ_READERS_RPC_KEY")
		if err != nil {
			return c, err
		}
		typing, err := shared.DedicatedKey("CHAT_READ_TYPING_RPC_KEY")
		if err != nil {
			return c, err
		}
		url := env("CHAT_READ_URL", "http://chat-read:8000")
		c.chat = target{owner, url, readers}
		// Preflight validates both routes even if typing is not negotiated.
		c.typing = target{owner, url, typing}
	} else if !c.typingDisabled {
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
	if _, err := shared.DedicatedKey("SESSION_REALTIME_RPC_KEY"); err != nil {
		return c, err
	}
	for _, t := range []target{c.identity, c.session, c.chat, c.typing, c.presence} {
		if t.name != "" && (!validOrigin(t.url, false) || !validKey(t.key)) {
			return c, errors.New("invalid " + t.name + " RPC configuration")
		}
	}
	return c, nil
}

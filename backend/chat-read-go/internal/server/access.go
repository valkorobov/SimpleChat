package server

import (
	"context"
	"errors"
	"net/http"
	"os"
	"strings"
	"sync/atomic"
	"time"

	"github.com/jackc/pgx/v5"

	"simplechat/chat-read/internal/query"
)

type accessAPI struct {
	keys  map[string]string
	stats map[string]*accessCounts
}

// ChatAccessOwner selects only the readers, typing-peer and peers RPCs.
func ChatAccessOwner() (string, error) {
	owner, ok := os.LookupEnv("SIMPLECHAT_CHAT_ACCESS_OWNER")
	if !ok {
		return "chat", nil
	}
	if owner != "chat" && owner != "chat-read" {
		return "", errors.New("invalid SIMPLECHAT_CHAT_ACCESS_OWNER")
	}
	return owner, nil
}

// DedicatedKey rejects reuse of a different RPC's secret in this process.
func DedicatedKey(name string) (string, error) {
	name = "SIMPLECHAT_" + name
	key := os.Getenv(name)
	if !tokenFormat.MatchString(key) {
		return "", errors.New("invalid " + name)
	}
	for _, entry := range os.Environ() {
		k, v, _ := strings.Cut(entry, "=")
		if k != name && v == key && strings.HasPrefix(k, "SIMPLECHAT_") &&
			(strings.HasSuffix(k, "_RPC_KEY") || k == "SIMPLECHAT_INTERNAL_TOKEN" || k == "SIMPLECHAT_CHAT_ACCESS_STATS_KEY") {
			return "", errors.New("reused " + name)
		}
	}
	return key, nil
}

func loadAccess() (accessAPI, error) {
	owner, err := ChatAccessOwner()
	if err != nil {
		return accessAPI{}, err
	}
	names := map[string]string{
		"readers":     "CHAT_READ_READERS_RPC_KEY",
		"peers":       "CHAT_READ_PRESENCE_RPC_KEY",
		"typing-peer": "CHAT_READ_TYPING_RPC_KEY",
	}
	a := accessAPI{keys: make(map[string]string)}
	if os.Getenv("SIMPLECHAT_CHAT_ACCESS_STATS") == "1" {
		a.stats = make(map[string]*accessCounts)
		for method := range names {
			a.stats[method] = &accessCounts{}
		}
	}
	for method, name := range names {
		if os.Getenv("SIMPLECHAT_"+name) == "" {
			continue
		}
		key, err := DedicatedKey(name)
		if err != nil {
			return accessAPI{}, err
		}
		a.keys[method] = key
	}
	// A reader deployed before the switch can serve Inbox and history alone.
	// With the complete set of credentials, preflight is possible before B.
	if (owner == "chat-read" || len(a.keys) != 0) && len(a.keys) != len(names) {
		return accessAPI{}, errors.New("missing Chat Read access credentials")
	}
	return a, nil
}

func (s *Server) registerAccess(mux *http.ServeMux) {
	for method, key := range s.access.keys {
		mux.HandleFunc("POST /internal/realtime/"+method, func(w http.ResponseWriter, r *http.Request) {
			if !authorized(r, key) {
				respond(w, nil, query.Fail(403, "forbidden"))
				return
			}
			op, err := accessRequest(r, method)
			if err != nil {
				respond(w, nil, err)
				return
			}
			if stats := s.access.stats[method]; stats != nil {
				values := make(map[string]int64)
				defer stats.record(time.Now(), values)
				r = r.WithContext(query.WithMetrics(r.Context(), values))
				w = &measuredResponse{w, values}
			}
			s.execute(w, r, op, nil)
		})
	}
	if s.access.stats != nil {
		mux.HandleFunc("GET /internal/access-stats", func(w http.ResponseWriter, r *http.Request) {
			if !authorized(r, s.inboxKey) {
				respond(w, nil, query.Fail(403, "forbidden"))
				return
			}
			values := make(map[string]int64)
			for method, stats := range s.access.stats {
				prefix := strings.ReplaceAll(method, "-", "_")
				values[prefix] = stats.calls.Load()
				values[prefix+"_results"] = stats.results.Load()
				values[prefix+"_failures"] = stats.failures.Load()
				values[prefix+"_pool_us"] = stats.pool.Load()
				values[prefix+"_sql_us"] = stats.sql.Load()
				values[prefix+"_rpc_us"] = stats.elapsed.Load()
			}
			respond(w, values, nil)
		})
	}
}

func accessRequest(r *http.Request, method string) (read, error) {
	// Match FastAPI's case-sensitive Body fields and ignore unrelated fields.
	var body map[string]any
	if parseBody(r, 4096, &body) != nil {
		return nil, invalidRequest
	}
	field := func(name string) (string, error) {
		raw, _ := body[name].(string)
		return identifier(raw)
	}
	switch method {
	case "readers":
		chat, err := field("chat_id")
		return func(ctx context.Context, tx pgx.Tx) (any, error) {
			return query.Readers(ctx, tx, chat)
		}, err
	case "peers":
		actor, err := field("account_id")
		return func(ctx context.Context, tx pgx.Tx) (any, error) {
			return query.PresencePeers(ctx, tx, actor)
		}, err
	case "typing-peer":
		actor, err := field("account_id")
		if err != nil {
			return nil, err
		}
		chat, err := field("chat_id")
		if err != nil {
			return nil, err
		}
		member, err := field("membership_id")
		return func(ctx context.Context, tx pgx.Tx) (any, error) {
			return query.TypingPeer(ctx, tx, actor, chat, member)
		}, err
	}
	return nil, invalidRequest
}

// Only aggregate counts and durations are exposed on disposable test stacks.
type accessCounts struct {
	calls, results, failures, pool, sql, elapsed atomic.Int64
}

func (a *accessCounts) record(start time.Time, values map[string]int64) {
	a.calls.Add(1)
	if values["status"] == http.StatusOK {
		a.results.Add(values["rows"])
	} else {
		a.failures.Add(1)
	}
	a.pool.Add(values["pool_acquire"])
	a.sql.Add(values["sql"])
	a.elapsed.Add(time.Since(start).Microseconds())
}

package server

import (
	"context"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"os"
	"regexp"
	"sync/atomic"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgxpool"

	"simplechat/chat-read/probe"
	"simplechat/chat-read/shared"
)

type repository interface {
	resolve(context.Context, request, timings) (session, bool, error)
	preview(context.Context, string, timings) (*preview, error)
	active(context.Context, []uuid.UUID, timings) ([]activeGrant, error)
}

type Server struct {
	pool                           *pgxpool.Pool
	db                             repository
	keys                           credentials
	monitor                        *shared.Monitor
	diagnostics                    *probe.Store
	resolve, resolveInbox, updated atomic.Uint64
	active                         activeCounters
}

func New(ctx context.Context, monitor *shared.Monitor) (*Server, error) {
	keys, err := loadKeys()
	if err != nil {
		return nil, err
	}
	diagnostics := probe.New()
	cfg, err := poolConfig(diagnostics != nil)
	if err != nil {
		return nil, err
	}
	pool, err := pgxpool.NewWithConfig(ctx, cfg)
	if err != nil {
		return nil, errors.New("cannot initialize Session pool")
	}
	if err = pool.Ping(ctx); err != nil {
		pool.Close()
		return nil, errors.New("cannot verify Session database")
	}
	return &Server{pool: pool, db: database{pool: pool, now: time.Now}, keys: keys, monitor: monitor, diagnostics: diagnostics}, nil
}

func (s *Server) Close() { s.pool.Close() }

type credentials map[string][]byte

var keyFormat = regexp.MustCompile("^[!-~]{32,}$")

func loadKeys() (credentials, error) {
	if os.Getenv("SIMPLECHAT_SERVICE") != "session" {
		return nil, errors.New("invalid Session service name")
	}
	keys := credentials{}
	seen := map[string]bool{os.Getenv("SIMPLECHAT_INTERNAL_TOKEN"): true}
	for _, name := range []string{"CHAT", "CHAT_READ", "CHAT_WRITE", "PROFILE", "PRESENCE", "NOTIFICATIONS", "CALLS", "FILE_DELIVERY", "INBOX", "REALTIME"} {
		key := os.Getenv("SIMPLECHAT_SESSION_" + name + "_RPC_KEY")
		if !keyFormat.MatchString(key) || seen[key] {
			return nil, errors.New("invalid Session RPC credentials")
		}
		seen[key] = true
		keys[name] = []byte(key)
	}
	return keys, nil
}

func (keys credentials) accepts(values []string, inbox bool) bool {
	if len(values) != 1 || values[0] == "" {
		return false
	}
	value := []byte(values[0])
	if inbox {
		return subtle.ConstantTimeCompare(value, keys["INBOX"]) == 1
	}
	match := 0
	for name, key := range keys {
		if name != "REALTIME" {
			match |= subtle.ConstantTimeCompare(value, key)
		}
	}
	return match == 1
}

func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()
	s.diagnostics.Register(mux)
	mux.HandleFunc("GET /health", func(w http.ResponseWriter, r *http.Request) {
		ctx, cancel := context.WithTimeout(r.Context(), 2*time.Second)
		defer cancel()
		if s.pool.Ping(ctx) != nil {
			replyError(w, 503, "service_unavailable")
			return
		}
		reply(w, 200, map[string]string{"service": "session"})
	})
	mux.HandleFunc("GET /internal/stats", s.stats)
	mux.HandleFunc("POST /internal/realtime/active", s.activeHandler)
	mux.HandleFunc("POST /internal/resolve", s.handler(false))
	mux.HandleFunc("POST /internal/resolve-inbox", s.handler(true))
	return s.monitor.Wrap(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		mux.ServeHTTP(w, r)
	}))
}

// Only counters, never credentials, IPs, user identifiers or SQL text.
func (s *Server) stats(w http.ResponseWriter, _ *http.Request) {
	p := s.pool.Stat()
	reply(w, 200, map[string]any{
		"resolve": s.resolve.Load(), "resolve_inbox": s.resolveInbox.Load(), "updated": s.updated.Load(),
		"active": s.active.requests.Load(), "active_ids": s.active.ids.Load(),
		"active_results": s.active.results.Load(), "active_failures": s.active.failures.Load(),
		"active_pool_us": s.active.acquire.Load(), "active_rpc_us": s.active.elapsed.Load(),
		"pool": map[string]any{
			"total": p.TotalConns(), "acquired": p.AcquiredConns(), "max": p.MaxConns(),
			"acquire": p.AcquireDuration().Microseconds(), "empty_wait": p.EmptyAcquireWaitTime().Microseconds(),
			"new": p.NewConnsCount(), "canceled": p.CanceledAcquireCount(),
		},
	})
}

func (s *Server) handler(inbox bool) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if !s.keys.accepts(r.Header.Values("X-Internal-Token"), inbox) {
			replyError(w, 403, "forbidden")
			return
		}
		var t timings
		if id := s.diagnostics.Trace(r); id != "" {
			t = timings{"attempts": 1, "updated": 0, "resolve_inbox": 0}
			if inbox {
				t["resolve_inbox"] = 1
			}
			start := time.Now()
			defer func() {
				t.observe("total", start)
				s.diagnostics.Add(id, t)
			}()
		}
		if inbox {
			s.resolveInbox.Add(1)
		} else {
			s.resolve.Add(1)
		}
		q, ok := decode(http.MaxBytesReader(w, r.Body, 64<<10))
		if !ok {
			replyError(w, 422, "invalid_request")
			return
		}
		ctx, cancel := context.WithTimeout(r.Context(), 4*time.Second)
		defer cancel()
		actor, updated, err := s.db.resolve(ctx, q, t)
		if errors.Is(err, denied) {
			replyError(w, 401, "invalid_session")
			return
		}
		if err != nil {
			s.monitor.Failure(ctx, "postgres")
			replyError(w, 503, "service_unavailable")
			return
		}
		if updated {
			s.updated.Add(1)
			if t != nil {
				t["updated"] = 1
			}
		}
		if !inbox {
			reply(w, 200, actor)
			return
		}
		p, err := s.db.preview(ctx, actor.AccountID, t)
		if err != nil {
			s.monitor.Failure(ctx, "postgres")
			replyError(w, 503, "service_unavailable")
			return
		}
		reply(w, 200, inboxResponse{actor, p})
	}
}

func decode(body io.Reader) (request, bool) {
	// All five fields are required by the internal schema. expected_id and
	// ip permit explicit null. In particular account_id cannot be supplied.
	var wire struct {
		Token      *string         `json:"access_token"`
		Client     string          `json:"client"`
		Activity   *bool           `json:"activity"`
		ExpectedID json.RawMessage `json:"expected_id"`
		IP         json.RawMessage `json:"ip"`
	}
	d := json.NewDecoder(body)
	d.DisallowUnknownFields()
	var q request
	if d.Decode(&wire) != nil || d.Decode(new(any)) != io.EOF || wire.Token == nil ||
		(wire.Client != "ios" && wire.Client != "web") || wire.Activity == nil ||
		json.Unmarshal(wire.ExpectedID, &q.ExpectedID) != nil || json.Unmarshal(wire.IP, &q.IP) != nil {
		return request{}, false
	}
	if q.ExpectedID != nil {
		id, err := uuid.Parse(*q.ExpectedID)
		if err != nil {
			return request{}, false
		}
		*q.ExpectedID = id.String()
	}
	q.Token = *wire.Token
	q.Client = wire.Client
	q.Activity = *wire.Activity
	return q, true
}

func replyError(w http.ResponseWriter, status int, code string) {
	reply(w, status, map[string]string{"code": code})
}

func reply(w http.ResponseWriter, status int, payload any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(payload)
}

// Package server provides Chat's opt-in message mutation endpoints.
package server

import (
	"context"
	_ "embed"
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"simplechat/chat-read/probe"
	"simplechat/chat-read/shared"
	"simplechat/chat-write/internal/write"
)

//go:embed grants.sql
var grantsSQL string

type Server struct {
	pool               *pgxpool.Pool
	identity           *shared.Resolver
	origin, profileKey string
	monitor            *shared.Monitor
	admission          *admission
	engine             write.Engine
	diagnostics        *probe.Store
}

func env(key, fallback string) string {
	if s := os.Getenv(key); s != "" {
		return s
	}
	return fallback
}

func verifyWriter(ctx context.Context, conn *pgx.Conn) error {
	var ok bool
	err := conn.QueryRow(ctx, `SELECT current_user='sc_chat_write' AND current_database()='chat_db'
 AND current_setting('simplechat.service', true)='chat' AND current_setting('application_name')='chat-write'
 AND (`+grantsSQL+`)`).Scan(&ok)
	if err != nil || !ok {
		return errors.New("invalid Chat Write database role or grants")
	}
	return nil
}

var tokenFormat = regexp.MustCompile("^[!-~]{32,}$")

func New(ctx context.Context, monitor *shared.Monitor) (*Server, error) {
	origin := env("SIMPLECHAT_WEB_ORIGIN", "https://localhost")
	parsed, err := url.Parse(origin)
	profile := os.Getenv("SIMPLECHAT_CHAT_WRITE_PROFILE_RPC_KEY")
	key := os.Getenv("SIMPLECHAT_CHAT_WRITE_IDENTITY_RPC_KEY")
	if os.Getenv("SIMPLECHAT_SERVICE") != "chat-write" || err != nil || parsed.Scheme != "https" || parsed.Hostname() == "" || "https://"+parsed.Host != origin || !tokenFormat.MatchString(profile) || key == profile {
		return nil, errors.New("invalid Chat Write configuration")
	}
	slots, err := strconv.Atoi(env("SIMPLECHAT_CHAT_SEND_CONCURRENCY", "0"))
	if err != nil || slots < 0 || slots > 128 {
		return nil, errors.New("invalid send concurrency")
	}
	maxConn, err := strconv.Atoi(env("SIMPLECHAT_CHAT_WRITE_POOL_SIZE", "8"))
	if err != nil || maxConn < 1 || maxConn > 128 {
		return nil, errors.New("invalid Chat Write pool size")
	}
	resolver, err := shared.NewResolver(env("SIMPLECHAT_IDENTITY_URL", "http://identity:8000"), key, monitor)
	if err != nil {
		return nil, err
	}
	dsn := strings.Replace(os.Getenv("SIMPLECHAT_DATABASE_URL"), "postgresql+asyncpg://", "postgresql://", 1)
	cfg, err := pgxpool.ParseConfig(dsn)
	if err != nil || cfg.ConnConfig.User != "sc_chat_write" || cfg.ConnConfig.Database != "chat_db" {
		return nil, errors.New("invalid Chat Write database configuration")
	}
	cfg.MaxConns = int32(maxConn)
	cfg.MaxConnIdleTime = 5 * time.Minute
	cfg.ConnConfig.RuntimeParams["application_name"] = "chat-write"
	diagnostics := probe.New()
	var tracer *write.Probe
	if diagnostics != nil {
		tracer = &write.Probe{}
		cfg.ConnConfig.Tracer = tracer
	}
	cfg.AfterConnect = verifyWriter
	pool, err := pgxpool.NewWithConfig(ctx, cfg)
	if err != nil {
		return nil, errors.New("cannot initialize Chat Write pool")
	}
	if err = pool.Ping(ctx); err != nil {
		pool.Close()
		return nil, errors.New("cannot verify Chat Write database")
	}
	s := &Server{pool: pool, identity: resolver, profileKey: profile, origin: origin, monitor: monitor, admission: newAdmission(slots)}
	s.diagnostics = diagnostics
	s.engine = write.Engine{Pool: pool, Refresh: s.refresh, Probe: tracer}
	return s, nil
}

func (s *Server) Close() { s.identity.Close(); s.pool.Close() }

func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()
	s.diagnostics.Register(mux)
	mux.HandleFunc("GET /health", func(w http.ResponseWriter, r *http.Request) {
		ctx, cancel := context.WithTimeout(r.Context(), 2*time.Second)
		defer cancel()
		respond(w, 200, map[string]string{"service": "chat-write"}, s.pool.Ping(ctx))
	})
	// Only the private service network can reach counters. No session data.
	mux.HandleFunc("GET /internal/admission", func(w http.ResponseWriter, r *http.Request) {
		timings := make(map[string]int64)
		if s.engine.Probe != nil {
			timings = s.engine.Probe.Timings()
		}
		pool := s.pool.Stat()
		timings["pool_acquire"] = pool.AcquireDuration().Microseconds()
		timings["pool_empty_wait"] = pool.EmptyAcquireWaitTime().Microseconds()
		respond(w, 200, s.admission.counters(timings), nil)
	})
	mux.HandleFunc("POST /v1/chats/{chat_id}/messages", s.mutation("send"))
	mux.HandleFunc("PATCH /v1/messages/{message_id}", s.mutation("edit"))
	mux.HandleFunc("DELETE /v1/messages/{message_id}", s.mutation("delete"))
	mux.HandleFunc("PUT /v1/messages/{message_id}/reactions/{emoji_id}", s.mutation("react"))
	mux.HandleFunc("DELETE /v1/messages/{message_id}/reactions/{emoji_id}", s.mutation("unreact"))
	return s.monitor.Wrap(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		mux.ServeHTTP(w, r)
	}))
}

func (s *Server) mutation(op string) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		var values map[string]int64
		if id := s.diagnostics.Trace(r); op == "send" && id != "" {
			start := time.Now()
			ctx, timings := write.WithTimings(probe.WithTrace(r.Context(), id))
			r = r.WithContext(ctx)
			values = timings
			defer func() {
				values["total"] = time.Since(start).Microseconds()
				s.diagnostics.Put(id, values)
			}()
		}
		body, err := readFields(r, op)
		if err != nil {
			respond(w, 0, nil, err)
			return
		}
		if op == "send" {
			if !s.admission.enter(r.Context(), values) {
				respond(w, 0, nil, unavailable)
				return
			}
			defer s.admission.leave(values)
		} else {
			s.admission.actions.Add(1)
		}
		start := time.Now()
		actor, err := s.identity.Authenticate(r, s.origin)
		identity := time.Since(start).Microseconds()
		s.admission.identityUS.Add(identity)
		if values != nil {
			values["identity"] = identity
		}
		if err != nil {
			respond(w, 0, nil, err)
			return
		}
		cmd, err := body.command(r, op, actor)
		if err != nil {
			respond(w, 0, nil, err)
			return
		}
		start = time.Now()
		ctx, cancel := context.WithTimeout(r.Context(), 15*time.Second)
		defer cancel()
		status, result, err := s.engine.Execute(ctx, cmd)
		execute := time.Since(start).Microseconds()
		s.admission.executeUS.Add(execute)
		if values != nil {
			values["execute"] = execute
		}
		var public *shared.Error
		if err != nil && !errors.As(err, &public) {
			s.monitor.Failure(ctx, "postgres")
		}
		respond(w, status, result, err)
	}
}

var unavailable = shared.Fail(503, "service_unavailable")

func respond(w http.ResponseWriter, status int, result any, err error) {
	var body []byte
	if err == nil {
		body, err = json.Marshal(result)
	}
	if err != nil {
		var e *shared.Error
		if !errors.As(err, &e) {
			e = &shared.Error{Status: 503, Code: "service_unavailable"}
		}
		status = e.Status
		body, _ = json.Marshal(map[string]string{"code": e.Code})
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	w.Write(body)
}

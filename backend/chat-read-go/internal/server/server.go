// Package server provides the Chat read API and internal snapshot and access RPCs.
package server

import (
	"context"
	"crypto/subtle"
	_ "embed"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"simplechat/chat-read/internal/observe"
	"simplechat/chat-read/internal/query"
	"simplechat/chat-read/probe"
)

//go:embed grants.sql
var grantsSQL string

type Server struct {
	pool             *pgxpool.Pool
	identity         *Resolver
	origin, inboxKey string
	access           accessAPI
	monitor          *observe.Monitor
	diagnostics      *probe.Store
}

func env(key, fallback string) string {
	if s := os.Getenv(key); s != "" {
		return s
	}
	return fallback
}

func verifyReader(ctx context.Context, conn *pgx.Conn) error {
	var ok bool
	err := conn.QueryRow(ctx, `SELECT current_user='sc_chat_read' AND current_database()='chat_db'
 AND current_setting('simplechat.service', true)='chat-read' AND current_setting('default_transaction_read_only')='on'
 AND (`+grantsSQL+`)`).Scan(&ok)
	if err != nil || !ok {
		return errors.New("invalid Chat Read database role or grants")
	}
	return nil
}

func New(ctx context.Context, monitor *observe.Monitor) (*Server, error) {
	origin := env("SIMPLECHAT_WEB_ORIGIN", "https://localhost")
	key := os.Getenv("SIMPLECHAT_INBOX_RPC_KEY")
	identityKey := os.Getenv("SIMPLECHAT_CHAT_READ_IDENTITY_RPC_KEY")
	if os.Getenv("SIMPLECHAT_SERVICE") != "chat-read" || !validOrigin(origin) || !tokenFormat.MatchString(key) || key == identityKey {
		return nil, errors.New("invalid Chat Read configuration")
	}
	access, err := loadAccess()
	if err != nil {
		return nil, err
	}
	resolver, err := NewResolver(env("SIMPLECHAT_IDENTITY_URL", "http://identity:8000"), identityKey, monitor.Retry, monitor.Failure)
	if err != nil {
		return nil, err
	}
	dsn := strings.Replace(os.Getenv("SIMPLECHAT_DATABASE_URL"), "postgresql+asyncpg://", "postgresql://", 1)
	cfg, err := pgxpool.ParseConfig(dsn)
	if err != nil || cfg.ConnConfig.User != "sc_chat_read" || cfg.ConnConfig.Database != "chat_db" {
		return nil, errors.New("invalid Chat Read database configuration")
	}
	cfg.MaxConns = 15
	cfg.MaxConnIdleTime = 5 * time.Minute
	cfg.AfterConnect = verifyReader
	diagnostics := probe.New()
	if diagnostics != nil || access.stats != nil {
		cfg.ConnConfig.Tracer = query.Diagnostics{}
	}
	pool, err := pgxpool.NewWithConfig(ctx, cfg)
	if err != nil {
		return nil, errors.New("cannot initialize Chat Read pool")
	}
	if err = pool.Ping(ctx); err != nil {
		pool.Close()
		return nil, errors.New("cannot verify Chat Read database")
	}
	return &Server{pool: pool, identity: resolver, origin: strings.TrimSuffix(origin, "/"), inboxKey: key, access: access, monitor: monitor, diagnostics: diagnostics}, nil
}

func (s *Server) Close() {
	s.identity.Close()
	s.pool.Close()
}

type read func(context.Context, pgx.Tx) (any, error)
type public func(*http.Request, string, string) (read, error)

func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()
	s.diagnostics.Register(mux)
	mux.HandleFunc("GET /health", func(w http.ResponseWriter, r *http.Request) {
		ctx, cancel := context.WithTimeout(r.Context(), 2*time.Second)
		defer cancel()
		respond(w, query.Record{"service": "chat-read"}, s.pool.Ping(ctx))
	})
	mux.HandleFunc("GET /v1/chats/{chat_id}/messages", s.measure(s.public(history)))
	mux.HandleFunc("GET /v1/chats/{chat_id}/messages/{message_id}/context", s.public(messageContext))
	mux.HandleFunc("GET /v1/chats/{chat_id}/events", s.public(events))
	mux.HandleFunc("POST /v1/chats/{chat_id}/forward-origins", s.public(origins))
	mux.HandleFunc("POST /internal/inbox/snapshot", s.measure(s.private(false)))
	mux.HandleFunc("POST /internal/inbox/snapshot-v2", s.measure(s.private(true)))
	s.registerAccess(mux)
	return s.monitor.Wrap(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		if r.Method == http.MethodHead {
			w.WriteHeader(405)
			return
		}
		mux.ServeHTTP(w, r)
	}))
}

func (s *Server) public(parse public) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		input, err := session(r, s.origin)
		if err != nil {
			respond(w, nil, err)
			return
		}
		done := measureStage(w, "identity")
		actor, err := s.identity.ResolveSession(r.Context(), input)
		done()
		if err != nil {
			respond(w, nil, err)
			return
		}
		chat, err := identifier(r.PathValue("chat_id"))
		if err != nil {
			respond(w, nil, err)
			return
		}
		op, err := parse(r, actor, chat)
		s.execute(w, r, op, err)
	}
}

func authorized(r *http.Request, key string) bool {
	tokens := r.Header.Values("X-Internal-Token")
	return key != "" && len(tokens) == 1 && subtle.ConstantTimeCompare([]byte(tokens[0]), []byte(key)) == 1
}

func (s *Server) private(v2 bool) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if !authorized(r, s.inboxKey) {
			respond(w, nil, query.Fail(403, "forbidden"))
			return
		}
		done := measureStage(w, "decode")
		op, err := snapshot(r, v2)
		done()
		s.execute(w, r, op, err)
	}
}

func (s *Server) execute(w http.ResponseWriter, r *http.Request, op read, err error) {
	if err != nil {
		respond(w, nil, err)
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 10*time.Second)
	defer cancel()
	var result any
	opts := pgx.TxOptions{IsoLevel: pgx.RepeatableRead, AccessMode: pgx.ReadOnly}
	err = pgx.BeginTxFunc(ctx, s.pool, opts, func(tx pgx.Tx) error {
		done := measureStage(w, "query")
		result, err = op(ctx, tx)
		done()
		return err
	})
	var publicErr *query.Error
	if err != nil && !errors.As(err, &publicErr) {
		s.monitor.Failure(ctx, "postgres")
	}
	respond(w, result, err)
}

func respond(w http.ResponseWriter, result any, err error) {
	done := measureStage(w, "encode")
	status := 200
	var body []byte
	if err == nil {
		body, err = json.Marshal(result)
	}
	if err != nil {
		var e *query.Error
		if !errors.As(err, &e) {
			e = &query.Error{Status: 503, Code: "service_unavailable"}
		}
		status = e.Status
		body, _ = json.Marshal(query.Record{"code": e.Code})
	}
	done()
	done = measureStage(w, "write")
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	n, _ := w.Write(body)
	done()
	if out, ok := w.(*measuredResponse); ok {
		out.values["response_bytes"] = int64(n)
		out.values["status"] = int64(status)
	}
}

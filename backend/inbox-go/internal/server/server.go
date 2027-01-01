// Package server owns the public list route. Only Chat can authorize a row.
package server

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"strconv"
	"time"

	"github.com/google/uuid"

	"simplechat/chat-read/probe"
	"simplechat/chat-read/shared"
	"simplechat/inbox/internal/cache"
	"simplechat/inbox/internal/rpc"
	"simplechat/inbox/internal/snapshot"
)

type upstream interface {
	WithContext(*http.Request) *http.Request
	Resolve(*http.Request) (uuid.UUID, json.RawMessage, *rpc.Error)
	Snapshot(context.Context, []byte, bool) ([]byte, *rpc.Error)
	Close()
}

type counters interface {
	Read(context.Context, uuid.UUID) (snapshot.Counts, error)
	Update(context.Context, uuid.UUID, snapshot.Counts, snapshot.Counts) error
	Prune(context.Context) error
	Close()
}

type Server struct {
	client      upstream
	counts      counters
	previews    *snapshot.Cache
	v2          bool
	caps        snapshot.Capabilities
	monitor     *shared.Monitor
	diagnostics *probe.Store
	stop        context.CancelFunc
	done        chan struct{}
}

func New(ctx context.Context, monitor *shared.Monitor) (*Server, error) {
	if os.Getenv("SIMPLECHAT_SERVICE") != "inbox" {
		return nil, errors.New("invalid Inbox service")
	}
	s := &Server{
		monitor: monitor, diagnostics: probe.New(),
		caps: snapshot.Capabilities{
			SavedMessages:           os.Getenv("SIMPLECHAT_SAVED_MESSAGES") == "1",
			Forwarding:              os.Getenv("SIMPLECHAT_FORWARDING") == "1",
			VoiceMessages:           os.Getenv("SIMPLECHAT_VOICE_MESSAGES") == "1",
			VoiceTranscription:      os.Getenv("SIMPLECHAT_VOICE_TRANSCRIPTION") == "1",
			LocalVoiceTranscription: os.Getenv("SIMPLECHAT_LOCAL_TRANSCRIPTION") == "1",
		},
	}
	switch os.Getenv("SIMPLECHAT_INBOX_SNAPSHOT") {
	case "", "v1":
	case "v2":
		s.v2 = true
	case "v2-preview":
		s.v2 = true
		s.previews = snapshot.NewCache()
	default:
		return nil, errors.New("invalid Inbox snapshot mode")
	}
	client, err := rpc.New()
	if err != nil {
		return nil, err
	}
	client.SetMonitor(monitor.Retry, monitor.Failure)
	client.SetTraces(s.diagnostics)
	s.client = client
	s.counts, err = cache.Open(ctx, os.Getenv("SIMPLECHAT_DATABASE_URL"))
	if err != nil {
		client.Close()
		return nil, err
	}

	background, cancel := context.WithCancel(context.Background())
	s.stop, s.done = cancel, make(chan struct{})
	go s.maintain(background)
	return s, nil
}

func (s *Server) maintain(ctx context.Context) {
	defer close(s.done)
	ticker := time.NewTicker(time.Minute)
	defer ticker.Stop()
	for {
		if s.previews != nil {
			s.previews.Prune()
		}
		call, cancel := context.WithTimeout(ctx, 10*time.Second)
		err := s.counts.Prune(call)
		cancel()
		if err != nil && ctx.Err() == nil {
			s.monitor.Failure(ctx, "postgres")
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

func (s *Server) Close() {
	s.stop()
	<-s.done
	s.client.Close()
	s.counts.Close()
}

func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()
	s.diagnostics.Register(mux)
	mux.HandleFunc("GET /health", func(w http.ResponseWriter, _ *http.Request) {
		// The derived cache may be offline. Lists can still be fetched in full.
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"service":"inbox"}`))
	})
	mux.HandleFunc("GET /v1/chats", s.list)
	return s.monitor.Wrap(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		if r.Method == http.MethodHead {
			w.WriteHeader(http.StatusMethodNotAllowed)
			return
		}
		mux.ServeHTTP(w, r)
	}))
}

type timings map[string]int64

func (t timings) stage(key string, start time.Time) {
	if t != nil {
		t[key] += time.Since(start).Microseconds()
	}
}

func (s *Server) list(w http.ResponseWriter, r *http.Request) {
	started := time.Now()
	r = s.client.WithContext(r)
	var t timings
	if id := s.diagnostics.Trace(r); id != "" {
		t = make(timings)
		defer func() { t.stage("total", started); s.diagnostics.Add(id, t) }()
	}
	data, err := s.read(r, t)
	if err != nil {
		if t != nil {
			t["status"] = int64(err.Status)
		}
		err.Write(w)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Content-Length", strconv.Itoa(len(data)))
	n, _ := w.Write(data)
	if t != nil {
		t["status"] = 200
		t["response_bytes"] = int64(n)
	}
}

const cacheTimeout = 250 * time.Millisecond

func (s *Server) read(r *http.Request, t timings) ([]byte, *rpc.Error) {
	ctx := r.Context()
	started := time.Now()
	account, system, failure := s.client.Resolve(r)
	t.stage("resolve", started)
	if failure != nil {
		return nil, failure
	}
	if snapshot.ValidatePreview(system) != nil {
		return nil, rpc.Unavailable(ctx)
	}

	started = time.Now()
	timeout, cancel := context.WithTimeout(ctx, cacheTimeout)
	known, readErr := s.counts.Read(timeout, account)
	cancel()
	t.stage("cache_read", started)
	previews := s.previews
	if readErr != nil {
		s.monitor.Failure(ctx, "postgres")
		known, previews = nil, nil
	}
	page, failure := s.fetch(ctx, account, known, s.v2, previews, t)
	if failure != nil {
		return nil, failure
	}
	if page == nil {
		// Retry an invalid snapshot exactly once, with no cache hints. Never
		// repeat session activity or publish a partial chat list.
		if t != nil {
			t["invalid_snapshot"] = 1
		}
		page, failure = s.fetch(ctx, account, nil, false, nil, t)
		if failure != nil {
			return nil, failure
		}
		if page == nil {
			return nil, rpc.Unavailable(ctx)
		}
		if previews != nil {
			previews.Discard(account, known)
		}
	}
	if readErr == nil {
		started = time.Now()
		timeout, cancel = context.WithTimeout(ctx, cacheTimeout)
		err := s.counts.Update(timeout, account, known, page.Counts)
		cancel()
		t.stage("cache_write", started)
		if err != nil {
			s.monitor.Failure(ctx, "postgres")
		}
	}
	started = time.Now()
	caps := s.caps
	caps.IncludeSaved = rpc.IncludeSaved(r)
	data, err := page.Render(system, caps)
	t.stage("render", started)
	if err != nil {
		return nil, rpc.Unavailable(ctx)
	}
	if t != nil {
		t["rows"] = int64(len(page.Counts))
		t["count_hits"] = int64(page.CountHits)
		t["preview_hits"] = int64(page.PreviewHits)
	}
	return data, nil
}

func (s *Server) fetch(ctx context.Context, account uuid.UUID, known snapshot.Counts, v2 bool, previews *snapshot.Cache, t timings) (*snapshot.Page, *rpc.Error) {
	req := snapshot.Prepare(account, known, v2, previews)
	body, err := req.Body()
	if err != nil {
		return nil, rpc.Unavailable(ctx)
	}
	started := time.Now()
	raw, failure := s.client.Snapshot(ctx, body, v2)
	t.stage("chat", started)
	if failure != nil {
		return nil, failure
	}
	if t != nil {
		t["list_response_bytes"] = int64(len(raw))
	}
	started = time.Now()
	page, err := req.Resolve(raw)
	t.stage("decode", started)
	if err != nil {
		return nil, nil
	}
	return page, nil
}

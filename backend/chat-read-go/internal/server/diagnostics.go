package server

import (
	"net/http"
	"time"

	"simplechat/chat-read/internal/query"
	"simplechat/chat-read/probe"
)

type measuredResponse struct {
	http.ResponseWriter
	values map[string]int64
}

func (s *Server) measure(next http.HandlerFunc) http.HandlerFunc {
	if s.diagnostics == nil {
		return next
	}
	return func(w http.ResponseWriter, r *http.Request) {
		id := s.diagnostics.Trace(r)
		if id == "" {
			next(w, r)
			return
		}
		start := time.Now()
		values := make(map[string]int64)
		ctx := query.WithMetrics(probe.WithTrace(r.Context(), id), values)
		next(&measuredResponse{w, values}, r.WithContext(ctx))
		values["total"] = time.Since(start).Microseconds()
		s.diagnostics.Put(id, values)
	}
}

func measureStage(w http.ResponseWriter, stage string) func() {
	if out, ok := w.(*measuredResponse); ok {
		start := time.Now()
		return func() { out.values[stage] += time.Since(start).Microseconds() }
	}
	return func() {}
}

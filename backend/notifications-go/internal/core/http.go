package core

import (
	"bytes"
	"crypto/subtle"
	"encoding/json"
	jsonv2 "encoding/json/v2"
	"errors"
	"io"
	"mime"
	"net/http"
	"strings"
)

type Error struct {
	Status int    `json:"-"`
	Code   string `json:"code"`
}

func (e *Error) Error() string            { return e.Code }
func Fail(status int, code string) *Error { return &Error{status, code} }
func Invalid() *Error                     { return Fail(422, "invalid_request") }
func Unavailable() *Error                 { return Fail(503, "service_unavailable") }

func Decode(r *http.Request, dest any) error {
	if content := r.Header.Get("Content-Type"); content != "" {
		mt, _, err := mime.ParseMediaType(content)
		if err != nil || mt != "application/json" && !(strings.HasPrefix(mt, "application/") && strings.HasSuffix(mt, "+json")) {
			return Invalid()
		}
	}
	const maxSize = 64 << 10
	data, err := io.ReadAll(io.LimitReader(r.Body, maxSize+1))
	if err != nil || len(data) > maxSize {
		return Invalid()
	}
	data = bytes.TrimSpace(data)
	if len(data) == 0 || data[0] != '{' {
		return Invalid()
	}
	return jsonv2.Unmarshal(data, dest, jsonv2.RejectUnknownMembers(true))
}

func Write(w http.ResponseWriter, status int, data any) {
	if status == http.StatusNoContent {
		w.WriteHeader(status)
		return
	}
	raw, err := json.Marshal(data)
	if err != nil {
		status = 503
		raw = []byte(`{"code":"service_unavailable"}`)
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_, _ = w.Write(raw)
}

type Handler func(http.ResponseWriter, *http.Request) *Error

func Handle(mux *http.ServeMux, pattern string, h Handler) {
	mux.HandleFunc(pattern, func(w http.ResponseWriter, r *http.Request) {
		if e := h(w, r); e != nil {
			Write(w, e.Status, e)
		}
	})
}

func (s *Service) Handler(mux *http.ServeMux) http.Handler {
	mux.HandleFunc("GET /health", func(w http.ResponseWriter, r *http.Request) {
		Write(w, 200, map[string]string{"service": "notifications"})
	})
	return s.Monitor.Wrap(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		// The token follows the actually matched route, never an untrusted
		// prefix (including escaped path components).
		_, pattern := mux.Handler(r)
		if strings.Contains(pattern, " /internal/") {
			key := s.RPC.webCallKey
			if strings.Contains(pattern, " /internal/voip/") {
				key = s.RPC.voipKey
			}
			values := r.Header.Values("X-Internal-Token")
			if len(values) != 1 || key == "" || subtle.ConstantTimeCompare([]byte(values[0]), []byte(key)) != 1 {
				Write(w, 403, Fail(403, "forbidden"))
				return
			}
		}
		if r.Method == http.MethodHead {
			w.WriteHeader(405)
			return
		}
		mux.ServeHTTP(w, r)
	}))
}

// Typed RPC errors are the only errors passed through to the public API.
func Public(err error) *Error {
	var e *Error
	if errors.As(err, &e) {
		return e
	}
	return Unavailable()
}

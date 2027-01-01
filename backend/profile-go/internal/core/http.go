package core

import (
	"encoding/json"
	"errors"
	"net"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"

	"simplechat/chat-read/shared"
)

const lookupPrefix = "/v1/profiles/by-username/"

var publicName = regexp.MustCompile(`^[A-Za-z0-9_]{4,32}$`)

func write(w http.ResponseWriter, status int, v any) {
	body, _ := json.Marshal(v)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_, _ = w.Write(body)
}

func fail(w http.ResponseWriter, status int, code string) {
	write(w, status, map[string]string{"code": code})
}

func limited(w http.ResponseWriter, wait int) bool {
	if wait == 0 {
		return false
	}
	w.Header().Set("Retry-After", strconv.Itoa(wait))
	fail(w, 429, "rate_limited")
	return true
}

func (s *Service) Handler() http.Handler {
	return s.Monitor.Wrap(http.HandlerFunc(s.serve))
}

func (s *Service) serve(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-Content-Type-Options", "nosniff")

	if r.Method == "GET" && strings.HasPrefix(r.URL.Path, lookupPrefix) {
		// The actual TCP peer shares one quota. Never trust a forwarded IP.
		peer, _, _ := net.SplitHostPort(r.RemoteAddr)
		if limited(w, s.peers.charge(peer, time.Now())) {
			return
		}
	}
	path := strings.TrimRight(r.URL.Path, "/")
	name, search := strings.CutPrefix(path, lookupPrefix)
	switch {
	case path == "/health":
		r.Pattern = "GET /health"
	case path == "/v1/me":
		r.Pattern = "GET /v1/me"
	case search && name != "" && !strings.Contains(name, "/"):
		r.Pattern = "GET " + lookupPrefix + "{username}"
	default:
		write(w, 404, map[string]string{"detail": "Not Found"})
		return
	}
	if path != r.URL.Path {
		// Match FastAPI's slash redirect before routing or authentication.
		// Use only the matched path and query, never a supplied host or scheme.
		target := url.URL{Path: path, RawQuery: r.URL.RawQuery}
		w.Header().Set("Location", target.RequestURI())
		w.WriteHeader(http.StatusTemporaryRedirect)
		return
	}
	if r.Method != "GET" {
		w.Header().Set("Allow", "GET")
		write(w, 405, map[string]string{"detail": "Method Not Allowed"})
		return
	}
	if r.URL.Path == "/health" {
		write(w, 200, map[string]string{"service": "profile"})
		return
	}
	var start time.Time
	if s.loadTimings {
		start = time.Now()
	}
	id, err := s.RPC.Authenticate(r, s.origin)
	if s.loadTimings {
		w.Header().Set("X-Load-Resolve-Us", strconv.FormatInt(time.Since(start).Microseconds(), 10))
	}
	if err != nil {
		var e *shared.Error
		if errors.As(err, &e) {
			fail(w, e.Status, e.Code)
		} else {
			fail(w, 503, unavailable.Error())
		}
		return
	}
	field, value := "account_id", id
	if search {
		if limited(w, s.actors.charge(id, time.Now())) {
			return
		}
		name = strings.TrimPrefix(name, "@")
		if !publicName.MatchString(name) {
			fail(w, 422, "invalid_username")
			return
		}
		field, value = "username", strings.ToLower(name)
	}
	if s.loadTimings {
		start = time.Now()
	}
	row, err := s.lookup(r.Context(), field, value)
	if s.loadTimings {
		w.Header().Set("X-Load-Lookup-Us", strconv.FormatInt(time.Since(start).Microseconds(), 10))
	}
	if err != nil {
		if errors.Is(err, ErrNotFound) {
			fail(w, 404, ErrNotFound.Error())
		} else {
			fail(w, 503, unavailable.Error())
		}
		return
	}
	// profile_version is for internal synchronization only.
	write(w, 200, struct {
		AccountID   string `json:"account_id"`
		Username    string `json:"username"`
		DisplayName string `json:"display_name"`
	}{row.AccountID.String(), row.Username, row.DisplayName})
}

package core

import (
	"context"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"io"
	"math"
	"mime"
	"net/http"
	"net/url"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/google/uuid"

	"simplechat/chat-read/shared"
)

const (
	publicPath     = "/v1/presence"
	connectPath    = "/internal/presence/connect"
	renewPath      = "/internal/presence/renew"
	disconnectPath = "/internal/presence/disconnect"
)

var invalidRequest = shared.Fail(422, "invalid_request")

func (s *Service) Handler() http.Handler {
	return s.monitor.Wrap(http.HandlerFunc(s.serve))
}

func respond(w http.ResponseWriter, status int, v any) {
	if status == http.StatusNoContent {
		w.WriteHeader(status)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

func (s *Service) serve(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	path := strings.TrimRight(r.URL.Path, "/")
	if s.access != nil && r.Method == http.MethodGet && r.URL.Path == "/internal/access-stats" {
		s.access.ServeHTTP(w, r)
		return
	}
	var method string
	switch path {
	case "/health", publicPath:
		method = http.MethodGet
	case connectPath, renewPath, disconnectPath:
		method = http.MethodPost
	default:
		respond(w, 404, map[string]string{"detail": "Not Found"})
		return
	}
	r.Pattern = method + " " + path
	if path != r.URL.Path {
		target := url.URL{Path: path, RawQuery: r.URL.RawQuery}
		w.Header().Set("Location", target.RequestURI())
		w.WriteHeader(http.StatusTemporaryRedirect)
		return
	}
	if method != r.Method {
		w.Header().Set("Allow", method)
		respond(w, 405, map[string]string{"detail": "Method Not Allowed"})
		return
	}
	parent := r.Context()
	if method == http.MethodPost {
		// Realtime may stop waiting after Redis has applied a transition.
		// Finish the visit and notification under our own deadline. A retry
		// sees the new state and cannot publish the transition again.
		parent = context.WithoutCancel(parent)
	}
	ctx, stop := context.WithTimeout(parent, 25*time.Second)
	defer stop()
	var result any
	var err error
	switch path {
	case "/health":
		if err = s.db.Ping(ctx); err == nil {
			err = s.redis.Ping(ctx).Err()
		}
		result = map[string]string{"service": "presence"}
	case publicPath:
		result, err = s.snapshotRequest(ctx, r)
	default:
		result, err = s.internal(ctx, r)
	}
	if err != nil {
		var e *shared.Error
		if errors.As(err, &e) {
			respond(w, e.Status, map[string]string{"code": e.Code})
		} else {
			respond(w, 503, map[string]string{"code": "presence_unavailable"})
		}
		return
	}
	if path == disconnectPath {
		respond(w, 204, nil)
		return
	}
	respond(w, 200, result)
}

func (s *Service) snapshotRequest(ctx context.Context, r *http.Request) (*page, error) {
	input, err := shared.ParseSession(r, s.origin)
	if err != nil {
		return nil, err
	}
	input.Activity = false
	account, err := s.rpc.ResolveSession(ctx, input)
	if err != nil {
		return nil, err
	}
	return s.visible(ctx, account)
}

func (s *Service) internal(ctx context.Context, r *http.Request) (any, error) {
	headers := r.Header.Values("X-Internal-Token")
	if len(headers) != 1 || subtle.ConstantTimeCompare([]byte(headers[0]), []byte(s.heartbeatKey)) != 1 {
		return nil, shared.Fail(403, "forbidden")
	}
	if raw := r.Header.Get("Content-Type"); raw != "" {
		media, _, err := mime.ParseMediaType(raw)
		if err != nil || !(media == "application/json" || strings.HasPrefix(media, "application/") && strings.HasSuffix(media, "+json")) {
			return nil, invalidRequest
		}
	}
	// FastAPI rejects extra or case-mismatched names. Go's struct decoder
	// otherwise accepts case-insensitive names and null scalar values.
	const limit = 128 << 10
	data, err := io.ReadAll(io.LimitReader(r.Body, limit+1))
	var body map[string]json.RawMessage
	if err != nil || len(data) > limit || json.Unmarshal(data, &body) != nil {
		return nil, invalidRequest
	}
	switch r.URL.Path {
	case connectPath:
		account, id := identifier(body["account_id"]), identifier(body["connection_id"])
		at, ok := timestamp(body["confirmed_at"])
		if len(body) != 3 || account == "" || id == "" || !ok {
			return nil, invalidRequest
		}
		return s.connect(ctx, connection{account, id}, at)
	case renewPath:
		var items []json.RawMessage
		if len(body) != 1 || json.Unmarshal(body["ids"], &items) != nil || len(items) < 1 || len(items) > batchSize {
			return nil, invalidRequest
		}
		ids := make([]string, len(items))
		for i, item := range items {
			ids[i] = identifier(item)
			if ids[i] == "" {
				return nil, invalidRequest
			}
		}
		slices.Sort(ids)
		return s.renew(ctx, slices.Compact(ids))
	case disconnectPath:
		id := identifier(body["connection_id"])
		lost := string(body["lost"])
		if len(body) != 2 || id == "" || (lost != "false" && lost != "true") {
			return nil, invalidRequest
		}
		return nil, s.disconnect(ctx, id, lost == "true")
	}
	return nil, invalidRequest
}

func identifier(raw json.RawMessage) string {
	var text string
	if json.Unmarshal(raw, &text) != nil || uuid.Validate(text) != nil {
		return ""
	}
	id, err := uuid.Parse(text)
	if err != nil {
		return ""
	}
	return id.String()
}

var (
	// Match AwareDatetime's ISO forms and reject offsets (24:00 or :60)
	// which time.Parse would silently normalize.
	awareISO = regexp.MustCompile(`^(\d{4}-\d\d-\d\d)[Tt ](\d\d:\d\d)(:\d\d(?:[.,]\d+)?)?(?:[Zz]|([+−-])([01]\d|2[0-3]):?([0-5]\d))$`)
	unixText = regexp.MustCompile(`^[+-]?[0-9.]+$`)
)

// A timestamp without an offset must not be interpreted as UTC. Unix
// instants in seconds or milliseconds already have an unambiguous offset.
func timestamp(raw json.RawMessage) (time.Time, bool) {
	var value string
	if len(raw) == 0 {
		return time.Time{}, false
	}
	if raw[0] == '"' {
		if json.Unmarshal(raw, &value) != nil {
			return time.Time{}, false
		}
		if m := awareISO.FindStringSubmatch(value); m != nil {
			seconds, zone := m[3], "Z"
			if seconds == "" {
				seconds = ":00"
			}
			if m[4] != "" {
				zone = strings.ReplaceAll(m[4], "−", "-") + m[5] + ":" + m[6]
			}
			at, err := time.Parse(time.RFC3339Nano, m[1]+"T"+m[2]+seconds+zone)
			if err != nil || at.Year() == 0 {
				return time.Time{}, false
			}
			return at.UTC().Truncate(time.Microsecond), true
		}
		if !unixText.MatchString(value) {
			return time.Time{}, false
		}
	} else {
		value = string(raw)
	}
	n, err := strconv.ParseFloat(value, 64)
	if err != nil {
		return time.Time{}, false
	}
	if n > 2e10 || n < -2e10 {
		n /= 1000
	}
	if !(n >= -62135596800 && n < 253402300800) {
		return time.Time{}, false
	}
	return time.UnixMicro(int64(math.Round(n * 1e6))).UTC(), true
}

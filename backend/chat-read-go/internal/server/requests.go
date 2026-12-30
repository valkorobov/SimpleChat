package server

import (
	"context"
	"encoding/json"
	"io"
	"mime"
	"net/http"
	"regexp"
	"strconv"
	"strings"

	"github.com/jackc/pgx/v5"

	"simplechat/chat-read/internal/query"
)

var positive = regexp.MustCompile("^[1-9][0-9]{0,18}$")

// Only the limit parameter uses FastAPI's integer coercion. Cursors have
// their own strict decimal-string contract, including the leading-zero rule.
var integerLimit = regexp.MustCompile(`^[+]?[0-9]+(_[0-9]+)*([.]0+)?$`)

func parseLimit(raw string) (int, error) {
	if n, err := strconv.Atoi(raw); err == nil {
		return n, nil
	}
	raw = strings.TrimSpace(raw)
	if !integerLimit.MatchString(raw) {
		return 0, invalidRequest
	}
	whole, _, _ := strings.Cut(raw, ".")
	return strconv.Atoi(strings.ReplaceAll(whole, "_", ""))
}

func page(r *http.Request, name string, defaultLimit, maxLimit int) (int64, int, error) {
	q := r.URL.Query()
	limit := defaultLimit
	if v, ok := q["limit"]; ok {
		n, err := parseLimit(v[len(v)-1])
		if err != nil || n < 1 || n > maxLimit {
			return 0, 0, invalidRequest
		}
		limit = n
	}
	v, ok := q[name]
	if !ok {
		if name == "before" {
			return 0, limit, nil
		}
		return 0, 0, invalidRequest
	}
	raw := v[len(v)-1]
	if raw == "0" && name == "after" {
		return 0, limit, nil
	}
	if !positive.MatchString(raw) {
		return 0, 0, invalidRequest
	}
	n, err := strconv.ParseInt(raw, 10, 64)
	if err != nil {
		return 0, 0, query.Fail(422, "invalid_cursor")
	}
	return n, limit, nil
}

func history(r *http.Request, actor, chat string) (read, error) {
	before, limit, err := page(r, "before", 50, 100)
	return func(ctx context.Context, tx pgx.Tx) (any, error) {
		return query.History(ctx, tx, actor, chat, before, limit)
	}, err
}

func events(r *http.Request, actor, chat string) (read, error) {
	after, limit, err := page(r, "after", 100, 200)
	return func(ctx context.Context, tx pgx.Tx) (any, error) {
		return query.Events(ctx, tx, actor, chat, after, limit)
	}, err
}

func messageContext(r *http.Request, actor, chat string) (read, error) {
	message, err := identifier(r.PathValue("message_id"))
	return func(ctx context.Context, tx pgx.Tx) (any, error) { return query.Context(ctx, tx, actor, chat, message) }, err
}

func parseBody(r *http.Request, limit int64, target any) error {
	if content := r.Header.Get("Content-Type"); content != "" {
		mediaType, _, err := mime.ParseMediaType(content)
		if err != nil || (mediaType != "application/json" && !(strings.HasPrefix(mediaType, "application/") && strings.HasSuffix(mediaType, "+json"))) {
			return invalidRequest
		}
	}
	data, err := io.ReadAll(io.LimitReader(r.Body, limit+1))
	if err != nil || int64(len(data)) > limit || json.Unmarshal(data, target) != nil {
		return invalidRequest
	}
	return nil
}

func origins(r *http.Request, actor, chat string) (read, error) {
	membership, err := identifier(r.Header.Get("X-Membership-Id"))
	if err != nil {
		return nil, err
	}
	var body map[string][]string
	if parseBody(r, 64<<10, &body) != nil || len(body) != 1 {
		return nil, invalidRequest
	}
	items := body["message_ids"]
	if len(items) < 1 || len(items) > 100 {
		return nil, invalidRequest
	}
	ids := make([]string, 0, len(items))
	seen := make(map[string]bool, len(items))
	for _, item := range items {
		id, err := identifier(item)
		if err != nil {
			return nil, err
		}
		if !seen[id] {
			seen[id] = true
			ids = append(ids, id)
		}
	}
	return func(ctx context.Context, tx pgx.Tx) (any, error) {
		return query.Origins(ctx, tx, actor, chat, membership, ids)
	}, nil
}

func snapshot(r *http.Request, v2 bool) (read, error) {
	var input struct {
		Account  string                       `json:"account_id"`
		Known    map[string][]json.RawMessage `json:"known"`
		Previews []string                     `json:"previews"`
	}
	if parseBody(r, 16<<20, &input) != nil || input.Known == nil || (v2 && input.Previews == nil) {
		return nil, invalidRequest
	}
	account, err := identifier(input.Account)
	if err != nil {
		return nil, err
	}
	known := make(map[string]query.Version, len(input.Known))
	for mid, parts := range input.Known {
		id, err := identifier(mid)
		if err != nil || len(parts) != 3 {
			return nil, invalidRequest
		}
		var v query.Version
		if json.Unmarshal(parts[0], &v.ChatID) != nil {
			return nil, invalidRequest
		}
		v.ChatID, err = identifier(v.ChatID)
		if err != nil {
			return nil, err
		}
		v.LastEventSeq, err = strconv.ParseInt(string(parts[1]), 10, 64)
		if err != nil {
			return nil, invalidRequest
		}
		v.LastReadSeq, err = strconv.ParseInt(string(parts[2]), 10, 64)
		if err != nil {
			return nil, invalidRequest
		}
		known[id] = v
	}
	previews := make(map[string]bool, len(input.Previews))
	for _, mid := range input.Previews {
		id, err := identifier(mid)
		if err != nil {
			return nil, err
		}
		previews[id] = true
	}
	return func(ctx context.Context, tx pgx.Tx) (any, error) {
		return query.Snapshot(ctx, tx, account, known, previews, v2)
	}, nil
}

package server

import (
	"context"
	"crypto/subtle"
	"encoding/json"
	"io"
	"net/http"
	"sync/atomic"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgtype"
)

// Session returns [account_id, session_id, generation] triples. The caller
// must match all three fields against the already consumed ticket.
type activeGrant [3]any

type activeCounters struct {
	requests, ids, results, failures, acquire, elapsed atomic.Uint64
}

func (s *Server) activeHandler(w http.ResponseWriter, r *http.Request) {
	values := r.Header.Values("X-Internal-Token")
	if len(values) != 1 || values[0] == "" || subtle.ConstantTimeCompare([]byte(values[0]), s.keys["REALTIME"]) != 1 {
		replyError(w, 403, "forbidden")
		return
	}
	ids, ok := decodeIDs(http.MaxBytesReader(w, r.Body, 4<<20))
	if !ok {
		replyError(w, 422, "invalid_request")
		return
	}
	s.active.requests.Add(1)
	s.active.ids.Add(uint64(len(ids)))
	t := timings{"attempts": 1, "active_ids": int64(len(ids))}
	start := time.Now()
	ctx, cancel := context.WithTimeout(r.Context(), 4*time.Second)
	defer cancel()
	rows, err := s.db.active(ctx, ids, t)
	t.observe("total", start)
	s.active.acquire.Add(uint64(t["acquire"]))
	s.active.elapsed.Add(uint64(t["total"]))
	if id := s.diagnostics.Trace(r); id != "" {
		s.diagnostics.Add(id, t)
	}
	if err != nil {
		s.active.failures.Add(1)
		s.monitor.Failure(ctx, "postgres")
		replyError(w, 503, "service_unavailable")
		return
	}
	s.active.results.Add(uint64(len(rows)))
	reply(w, 200, rows)
}

func decodeIDs(body io.Reader) ([]uuid.UUID, bool) {
	// Match FastAPI's embedded set[UUID]. An empty array is valid, but
	// missing, null, non-array or malformed IDs must reject the entire batch.
	var fields map[string]json.RawMessage
	var raw []string
	d := json.NewDecoder(body)
	if d.Decode(&fields) != nil || d.Decode(new(any)) != io.EOF ||
		json.Unmarshal(fields["ids"], &raw) != nil || raw == nil {
		return nil, false
	}
	ids := make([]uuid.UUID, 0, len(raw))
	seen := make(map[uuid.UUID]struct{}, len(raw))
	for _, value := range raw {
		id, err := uuid.Parse(value)
		if err != nil || (len(value) == 38 && (value[0] != '{' || value[37] != '}')) {
			return nil, false
		}
		if _, ok := seen[id]; !ok {
			ids = append(ids, id)
			seen[id] = struct{}{}
		}
	}
	return ids, true
}

func (db database) active(ctx context.Context, ids []uuid.UUID, t timings) ([]activeGrant, error) {
	batch := make([]pgtype.UUID, len(ids))
	for i, id := range ids {
		batch[i] = pgtype.UUID{Bytes: id, Valid: true}
	}
	start := t.start()
	conn, err := db.pool.Acquire(ctx)
	t.observe("acquire", start)
	if err != nil {
		return nil, err
	}
	defer conn.Release()
	// One read-only statement, one snapshot, one clock reading. No session
	// touches or token resolution and no permission cache across batches.
	now := db.now().UTC()
	start = t.start()
	defer t.observe("sql", start)
	rows, err := conn.Query(ctx, `SELECT account_id::text, id::text, generation
		FROM sessions WHERE id = ANY($1::uuid[]) AND revoked_at IS NULL
		AND access_expires_at > $2 AND last_user_activity_at > $3`, batch, now, now.Add(-inactivity))
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	grants := make([]activeGrant, 0, len(ids))
	for rows.Next() {
		var accountID, sessionID string
		var generation int
		if err := rows.Scan(&accountID, &sessionID, &generation); err != nil {
			return nil, err
		}
		grants = append(grants, activeGrant{accountID, sessionID, generation})
	}
	return grants, rows.Err()
}

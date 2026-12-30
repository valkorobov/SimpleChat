package server

import (
	"context"
	"encoding/json"
	"regexp"
	"slices"
	"strings"
	"unicode/utf8"

	"github.com/jackc/pgx/v5"

	"simplechat/chat-write/internal/write"
)

type profile struct {
	ID       string `json:"account_id"`
	Username string `json:"username"`
	Display  string `json:"display_name"`
	Version  int64  `json:"profile_version"`
}

var username = regexp.MustCompile("^[a-z0-9_]{4,32}$")

// Refresh only the requested profiles, outside any conversation lock. A
// partial or duplicate snapshot cannot authorize a stale mention label.
func (s *Server) refresh(ctx context.Context, ids []string) error {
	ids = slices.Clone(ids)
	slices.Sort(ids)
	ids = slices.Compact(ids)
	var records []profile
	// Leave room under the RPC client's response cap for non-ASCII names.
	for batch := range slices.Chunk(ids, 100) {
		body, err := s.identity.ProfileSnapshot(ctx, s.profileKey, batch)
		if err != nil {
			return unavailable
		}
		var rows []profile
		if json.Unmarshal(body, &rows) != nil || len(rows) != len(batch) {
			return unavailable
		}
		slices.SortFunc(rows, func(a, b profile) int {
			return strings.Compare(a.ID, b.ID)
		})
		for i, row := range rows {
			if row.ID != batch[i] || row.Version < 1 || !username.MatchString(row.Username) || row.Display == "" || utf8.RuneCountInString(row.Display) > 80 {
				return unavailable
			}
		}
		records = append(records, rows...)
	}
	payload, err := json.Marshal(records)
	if err != nil {
		return err
	}
	return write.WithOutbox(ctx, s.pool, func(tx pgx.Tx) error {
		result, err := tx.Exec(ctx, mergeProfiles, payload)
		if err == nil && result.RowsAffected() > 0 {
			_, err = tx.Exec(ctx, "SELECT pg_notify('chat_write_outbox','')")
		}
		return err
	})
}

// Preserve the monotonic profile projection and peer invalidation used by
// the Kafka consumer. Duplicate or older snapshots emit no extra events.
const mergeProfiles = `
WITH snapshot AS (
 SELECT * FROM jsonb_to_recordset($1::jsonb)
 AS p(account_id uuid,username text,display_name text,profile_version bigint)
), changed AS (
 INSERT INTO chat_profiles(account_id,username,display_name,profile_version,updated_at)
 SELECT p.*,now() FROM snapshot p
 LEFT JOIN chat_profiles old USING(account_id)
 WHERE old.account_id IS NULL OR old.profile_version<p.profile_version
 ORDER BY p.account_id
 ON CONFLICT(account_id) DO UPDATE SET
 username=excluded.username,display_name=excluded.display_name,
 profile_version=excluded.profile_version,updated_at=excluded.updated_at
 WHERE chat_profiles.profile_version<excluded.profile_version
 RETURNING account_id,profile_version
)
INSERT INTO service_outbox(topic,key,kind,payload)
SELECT DISTINCT 'chat.events.v1',peer.account_id,'user.changed','{}'::jsonb
FROM changed JOIN memberships me USING(account_id)
JOIN chats c ON c.id=me.chat_id AND c.closed_at IS NULL
JOIN memberships peer ON peer.chat_id=c.id AND peer.account_id<>me.account_id
WHERE changed.profile_version>1`

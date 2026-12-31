// Package cache stores only versioned unread counts. Membership and visibility
// always come from a fresh Chat snapshot, even on a full cache hit.
package cache

import (
	"bytes"
	"context"
	"errors"
	"slices"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"simplechat/inbox/internal/snapshot"
)

type Store struct{ pool *pgxpool.Pool }

func verify(ctx context.Context, conn *pgx.Conn) error {
	var ok bool
	err := conn.QueryRow(ctx, `SELECT current_user='sc_inbox' AND current_database()='inbox_db'
		AND current_setting('simplechat.service', true)='inbox'`).Scan(&ok)
	if err != nil || !ok {
		return errors.New("invalid Inbox database role")
	}
	return nil
}

func Open(ctx context.Context, dsn string) (*Store, error) {
	cfg, err := pgxpool.ParseConfig(dsn)
	if err != nil || cfg.ConnConfig.User != "sc_inbox" || cfg.ConnConfig.Database != "inbox_db" {
		return nil, errors.New("invalid Inbox database configuration")
	}
	cfg.MaxConns = 15
	cfg.MaxConnIdleTime = 5 * time.Minute
	cfg.AfterConnect = verify
	pool, err := pgxpool.NewWithConfig(ctx, cfg)
	if err != nil {
		return nil, errors.New("cannot initialize Inbox database")
	}
	if err = pool.Ping(ctx); err != nil {
		pool.Close()
		return nil, errors.New("cannot verify Inbox database")
	}
	return &Store{pool}, nil
}

func (s *Store) Close() { s.pool.Close() }

func (s *Store) Read(ctx context.Context, account uuid.UUID) (snapshot.Counts, error) {
	rows, err := s.pool.Query(ctx, `SELECT membership_id, chat_id, last_event_seq, last_read_seq, unread_count
	FROM inbox_counts WHERE account_id=$1 AND cached_at > now() - interval '1 day'`, account)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := make(snapshot.Counts)
	for rows.Next() {
		var mid uuid.UUID
		var c snapshot.Count
		if err := rows.Scan(&mid, &c.ChatID, &c.Event, &c.Read, &c.Unread); err != nil {
			return nil, err
		}
		result[mid] = c
	}
	return result, rows.Err()
}

const upsert = `
INSERT INTO inbox_counts (account_id, chat_id, membership_id, last_event_seq, last_read_seq, unread_count)
SELECT $1, chat, mid, event_seq, read_seq, unread FROM unnest(
    $2::uuid[], $3::uuid[], $4::bigint[], $5::bigint[], $6::bigint[]
) AS c(chat, mid, event_seq, read_seq, unread)
ON CONFLICT (account_id, chat_id, membership_id) DO UPDATE SET
    last_event_seq=excluded.last_event_seq, last_read_seq=excluded.last_read_seq,
    unread_count=excluded.unread_count, cached_at=now()
WHERE excluded.last_event_seq>=inbox_counts.last_event_seq
  AND excluded.last_read_seq>=inbox_counts.last_read_seq`

const remove = `
DELETE FROM inbox_counts c USING unnest(
    $2::uuid[], $3::uuid[], $4::bigint[], $5::bigint[]
) AS old(chat, mid, event_seq, read_seq)
WHERE c.account_id=$1 AND c.chat_id=old.chat AND c.membership_id=old.mid
  AND c.last_event_seq=old.event_seq AND c.last_read_seq=old.read_seq`

func apply(ctx context.Context, tx pgx.Tx, account uuid.UUID, ids []uuid.UUID, counts snapshot.Counts, deleting bool) error {
	// Use a stable lock order and bounded arrays even for large accounts.
	slices.SortFunc(ids, func(a, b uuid.UUID) int { return bytes.Compare(a[:], b[:]) })
	for batch := range slices.Chunk(ids, 500) {
		n := len(batch)
		chats := make([]uuid.UUID, n)
		events, reads, unread := make([]int64, n), make([]int64, n), make([]int64, n)
		for i, mid := range batch {
			v := counts[mid]
			chats[i], events[i], reads[i], unread[i] = v.ChatID, v.Event, v.Read, v.Unread
		}
		var err error
		if deleting {
			_, err = tx.Exec(ctx, remove, account, chats, batch, events, reads)
		} else {
			_, err = tx.Exec(ctx, upsert, account, chats, batch, events, reads, unread)
		}
		if err != nil {
			return err
		}
	}
	return nil
}

func (s *Store) Update(ctx context.Context, account uuid.UUID, previous, current snapshot.Counts) error {
	var changed, removed []uuid.UUID
	for mid, v := range current {
		if old, ok := previous[mid]; !ok || old != v {
			changed = append(changed, mid)
		}
	}
	for mid := range previous {
		if _, ok := current[mid]; !ok {
			removed = append(removed, mid)
		}
	}
	if len(changed)+len(removed) == 0 {
		return nil
	}
	return pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		if err := apply(ctx, tx, account, changed, current, false); err != nil {
			return err
		}
		return apply(ctx, tx, account, removed, previous, true)
	})
}

func (s *Store) Prune(ctx context.Context) error {
	return pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		if _, err := tx.Exec(ctx, `DELETE FROM inbox_counts WHERE cached_at <= now() - interval '1 day'`); err != nil {
			return err
		}
		_, err := tx.Exec(ctx, `DELETE FROM inbox_counts WHERE ctid IN (
		  SELECT ctid FROM inbox_counts ORDER BY cached_at DESC OFFSET 100000)`)
		return err
	})
}

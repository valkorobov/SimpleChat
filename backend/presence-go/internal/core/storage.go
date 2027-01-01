package core

import (
	"context"
	_ "embed"
	"errors"
	"slices"
	"time"

	"github.com/redis/go-redis/v9"
)

// Keep keys, Lua and fractional Unix timestamps compatible with Python.
// A rolling replacement must be able to renew a previous process's sockets.
const defaultPrefix = "simplechat:{presence}:"
const defaultChannel = "simplechat_chat_changes"

//go:embed pulse.lua
var pulseSource string

//go:embed close.lua
var closeSource string

//go:embed expire.lua
var expireSource string

var (
	pulseScript  = redis.NewScript(pulseSource)
	closeScript  = redis.NewScript(closeSource)
	expireScript = redis.NewScript(expireSource)
)

func score(t time.Time) float64 { return float64(t.UnixMicro()) / 1e6 }

type connection struct{ account, id string }

func (s *Service) keys(c connection) []string {
	return []string{s.prefix + "index", s.prefix + "account:" + c.account, s.prefix + "socket:" + c.id, s.prefix + "closed:" + c.id}
}

func (c connection) args(op string, at, cutoff time.Time) []any {
	return []any{op, c.account, c.id, score(at), score(cutoff), int(lease / time.Second)}
}

// Pulse returns 0 for rejected, 1 for accepted and 2 for an online transition.
func (s *Service) pulse(ctx context.Context, c connection, op string, at, cutoff time.Time) (int, error) {
	return pulseScript.Run(ctx, s.redis, s.keys(c), c.args(op, at, cutoff)...).Int()
}

// Look up all owners together. Lua rechecks each lease atomically because a
// disconnect may race the window between reading the owners and renewing.
func (s *Service) owners(ctx context.Context, ids []string) ([]connection, error) {
	keys := make([]string, len(ids))
	for i, id := range ids {
		keys[i] = s.prefix + "socket:" + id
	}
	owners, err := s.redis.MGet(ctx, keys...).Result()
	if err != nil {
		return nil, err
	}
	found := make([]connection, 0, len(owners))
	for i, owner := range owners {
		if owner == nil {
			continue
		}
		account, ok := owner.(string)
		if !ok || !canonical(account) {
			return nil, errors.New("invalid socket owner")
		}
		found = append(found, connection{account, ids[i]})
	}
	return found, nil
}

func (s *Service) renew(ctx context.Context, ids []string) ([]string, error) {
	now := s.now()
	sockets, err := s.owners(ctx, ids)
	if err != nil {
		return nil, err
	}
	live := make([]string, 0, len(sockets))
	if len(sockets) == 0 {
		return live, nil
	}
	pipe := s.redis.Pipeline()
	cmds := make([]*redis.Cmd, len(sockets))
	cutoff := now.Add(-lease)
	for i, c := range sockets {
		cmds[i] = pulseScript.EvalSha(ctx, pipe, s.keys(c), c.args("renew", now, cutoff)...)
	}
	if _, err = pipe.Exec(ctx); err != nil {
		if !redis.HasErrorPrefix(err, "NOSCRIPT") {
			return nil, err
		}
		// Only retry commands proven not to have run. Never replay a partial
		// pipeline after a timeout or unknown transport failure.
		if err = pulseScript.Load(ctx, s.redis).Err(); err != nil {
			return nil, err
		}
		for i, cmd := range cmds {
			if redis.HasErrorPrefix(cmd.Err(), "NOSCRIPT") {
				c := sockets[i]
				cmds[i] = pulseScript.EvalSha(ctx, pipe, s.keys(c), c.args("renew", now, cutoff)...)
			}
		}
		if _, err = pipe.Exec(ctx); err != nil {
			return nil, err
		}
	}
	accounts := make([]string, 0, len(sockets))
	for i, cmd := range cmds {
		status, err := cmd.Int()
		if err != nil {
			return nil, err
		}
		if status != 0 {
			live = append(live, sockets[i].id)
			accounts = append(accounts, sockets[i].account)
		}
	}
	if len(accounts) > 0 {
		err = s.record(ctx, accounts, now)
	}
	return live, err
}

// One statement in UUID order for the whole batch. No DB connection is held
// while waiting for Redis or for a permission check.
func (s *Service) record(ctx context.Context, accounts []string, at time.Time) error {
	slices.Sort(accounts)
	_, err := s.db.Exec(ctx, `INSERT INTO account_presence (account_id,last_seen_at)
     SELECT id,$2 FROM unnest($1::text[]::uuid[]) AS owners(id) ORDER BY id
     ON CONFLICT (account_id) DO UPDATE SET last_seen_at=GREATEST(account_presence.last_seen_at,excluded.last_seen_at)`,
		slices.Compact(accounts), at)
	if err != nil {
		s.monitor.Failure(ctx, "postgres")
	}
	return err
}

// Zero time denotes online. Accounts with neither a live socket nor a
// previously confirmed visit are deliberately absent.
func (s *Service) snapshot(ctx context.Context, accounts []string, cutoff time.Time) (map[string]time.Time, error) {
	states := make(map[string]time.Time, len(accounts))
	for batch := range slices.Chunk(accounts, batchSize) {
		scores, err := s.redis.ZMScore(ctx, s.prefix+"index", batch...).Result()
		if err != nil {
			return nil, err
		}
		var offline []string
		for i, pulse := range scores {
			if pulse > score(cutoff) {
				states[batch[i]] = time.Time{}
			} else {
				offline = append(offline, batch[i])
			}
		}
		if len(offline) == 0 {
			continue
		}
		if err := s.lastVisits(ctx, offline, states); err != nil {
			s.monitor.Failure(ctx, "postgres")
			return nil, err
		}
	}
	return states, nil
}

func (s *Service) lastVisits(ctx context.Context, offline []string, states map[string]time.Time) error {
	rows, err := s.db.Query(ctx, `SELECT account_id::text,last_seen_at FROM account_presence WHERE account_id=ANY($1::text[]::uuid[])`, offline)
	if err != nil {
		return err
	}
	defer rows.Close()
	for rows.Next() {
		var account string
		var last time.Time
		if err = rows.Scan(&account, &last); err != nil {
			return err
		}
		states[account] = last.UTC()
	}
	return rows.Err()
}

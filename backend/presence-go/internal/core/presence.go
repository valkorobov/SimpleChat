package core

import (
	"context"
	"encoding/json"
	"errors"
	"log"
	"maps"
	"net/http/httptrace"
	"slices"
	"sync/atomic"
	"time"

	"github.com/google/uuid"
	"github.com/redis/go-redis/v9"
)

type contact struct {
	ChatID     string     `json:"chat_id"`
	Online     bool       `json:"online"`
	LastSeenAt *time.Time `json:"last_seen_at"`
}
type page struct {
	ServerTime time.Time `json:"server_time"`
	Items      []contact `json:"items"`
}

func canonical(s string) bool {
	id, err := uuid.Parse(s)
	return err == nil && id.String() == s
}

type contacts map[string]string // chat -> peer

func (peers contacts) accounts() []string {
	ids := slices.Sorted(maps.Values(peers))
	return slices.Compact(ids)
}

func (s *Service) peers(ctx context.Context, account string) (_ contacts, err error) {
	if s.access != nil {
		start := time.Now()
		totals := s.access.Counters
		totals["peers_checks"].Add(1)
		defer func() {
			totals["peers_rpc_us"].Add(time.Since(start).Microseconds())
			if err != nil {
				totals["peers_failures"].Add(1)
			}
		}()
		// Record each acquisition independently so retry backoff is excluded
		// from pool time. The resolver also serves unrelated session RPCs.
		var attempted atomic.Bool
		var since atomic.Int64
		ctx = httptrace.WithClientTrace(ctx, &httptrace.ClientTrace{
			GetConn: func(string) {
				since.Store(time.Since(start).Microseconds())
				totals["peers"].Add(1)
				if attempted.Swap(true) {
					totals["peers_retries"].Add(1)
				}
			},
			GotConn: func(httptrace.GotConnInfo) {
				totals["peers_pool_us"].Add(time.Since(start).Microseconds() - since.Load())
			},
		})
	}
	b, err := s.rpc.PresencePeers(ctx, s.chatOwner, s.chatURL, s.chatKey, account)
	if err != nil {
		return nil, err
	}
	var peers contacts
	if json.Unmarshal(b, &peers) != nil || peers == nil {
		return nil, errors.New("invalid contacts")
	}
	for chat, peer := range peers {
		if !canonical(chat) || !canonical(peer) {
			return nil, errors.New("invalid contact")
		}
	}
	return peers, nil
}

func (s *Service) visible(ctx context.Context, actor string) (*page, error) {
	peers, err := s.peers(ctx, actor)
	if err != nil {
		return nil, err
	}
	now := s.now()
	states, err := s.snapshot(ctx, peers.accounts(), now.Add(-lease))
	if err != nil {
		return nil, err
	}
	result := &page{ServerTime: now, Items: make([]contact, 0, len(states))}
	for chat, peer := range peers {
		last, ok := states[peer]
		if !ok {
			continue
		}
		item := contact{ChatID: chat, Online: last.IsZero()}
		if !item.Online {
			item.LastSeenAt = &last
		}
		result.Items = append(result.Items, item)
	}
	return result, nil
}

// Re-authorize recipients for each transition. The channel carries neither
// the subject nor the new status. Clients then fetch a fresh snapshot.
func (s *Service) notify(ctx context.Context, account string) error {
	peers, err := s.peers(ctx, account)
	if err != nil || len(peers) == 0 {
		return err
	}
	pipe := s.redis.Pipeline()
	for _, recipient := range peers.accounts() {
		pipe.Publish(ctx, s.channel, "presence:"+recipient)
	}
	_, err = pipe.Exec(ctx)
	return err
}

func (s *Service) connect(ctx context.Context, c connection, confirmed time.Time) (bool, error) {
	now := s.now()
	cutoff := now.Add(-lease)
	if !confirmed.After(cutoff) || confirmed.After(now.Add(5*time.Second)) {
		return false, nil
	}
	if confirmed.After(now) {
		confirmed = now
	}
	status, err := s.pulse(ctx, c, "connect", confirmed, cutoff)
	if err != nil || status == 0 {
		return false, err
	}
	if err = s.record(ctx, []string{c.account}, confirmed); err != nil {
		return false, err
	}
	if status == 2 {
		err = s.notify(ctx, c.account)
	}
	return true, err
}

func (s *Service) disconnect(ctx context.Context, id string, lost bool) error {
	now := s.now()
	// Mark the ID closed even if its delayed registration hasn't arrived yet.
	keys := []string{s.prefix + "socket:" + id, s.prefix + "closed:" + id}
	account, err := closeScript.Run(ctx, s.redis, keys, int(2*lease/time.Second)).Text()
	if errors.Is(err, redis.Nil) {
		return nil
	}
	if err != nil {
		return err
	}
	if !canonical(account) {
		return errors.New("invalid owner")
	}
	status, err := s.pulse(ctx, connection{account, id}, "disconnect", now, now.Add(-lease))
	if err != nil || status == 0 {
		return err
	}
	if !lost {
		if err = s.record(ctx, []string{account}, now); err != nil {
			return err
		}
	}
	if status == 2 {
		return s.notify(ctx, account)
	}
	return nil
}

func (s *Service) expire(ctx context.Context) (bool, error) {
	account, err := expireScript.Run(ctx, s.redis, []string{s.prefix + "index"}, score(s.now().Add(-lease))).Text()
	if errors.Is(err, redis.Nil) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	if !canonical(account) {
		return false, errors.New("invalid expired account")
	}
	return true, s.notify(ctx, account)
}

func (s *Service) Cleanup(ctx context.Context) {
	for ctx.Err() == nil {
		removed, err := s.expire(ctx)
		if err != nil && ctx.Err() == nil {
			log.Print("Presence cleanup unavailable, retrying on next interval")
		}
		if removed && err == nil {
			continue
		}
		select {
		case <-time.After(5 * time.Second):
		case <-ctx.Done():
			return
		}
	}
}

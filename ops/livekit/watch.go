package main

import (
	"context"
	"errors"
	"log"
	"sync"
	"time"

	"github.com/golang-jwt/jwt/v5"
)

const (
	verifyEvery = 4 * time.Second
	// A sweep can run longer than the ticker interval during a temporary stall.
	// Reserve two full sweeps after expiry, even for an outage just before
	// the previous sweep completed. 15 + 7 + 7 = 29 seconds.
	sweepTimeout   = 7 * time.Second
	maxUnconfirmed = 15 * time.Second
)

type leases struct {
	sync.Mutex
	confirmed map[seat]time.Time
}

func (l *leases) confirm(who seat, at time.Time) {
	l.Lock()
	defer l.Unlock()
	if at.After(l.confirmed[who]) {
		l.confirmed[who] = at
	}
}

func (l *leases) forget(who seat, prev time.Time) {
	l.Lock()
	defer l.Unlock()
	if l.confirmed[who] == prev {
		delete(l.confirmed, who)
	}
}

func (l *leases) snapshot() map[seat]time.Time {
	l.Lock()
	defer l.Unlock()
	out := make(map[seat]time.Time, len(l.confirmed))
	for k, v := range l.confirmed {
		out[k] = v
	}
	return out
}

func (g *gateway) rpc(ctx context.Context, action, room string, body, result any) error {
	token := jwt.NewWithClaims(jwt.SigningMethodHS256, jwt.MapClaims{
		"iss": g.key, "exp": time.Now().Add(time.Minute).Unix(),
		"video": map[string]any{"roomAdmin": true, "room": room},
	})
	raw, err := token.SignedString([]byte(g.secret))
	if err != nil {
		return err
	}
	// Both calls are idempotent. Retry a transient local control-plane
	// failure within the same sweep, never extending its absolute deadline.
	for attempt := 1; attempt <= 3; attempt++ {
		err = g.post(ctx, g.sfu+apiPrefix+action, raw, body, result)
		if err == nil {
			return nil
		}
		log.Printf("RoomService %s unavailable (attempt %d)", action, attempt)
		if attempt == 3 {
			break
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(150 * time.Millisecond):
		}
	}
	return errors.New("RoomService " + action + " unavailable")
}

func (g *gateway) inspectRoom(ctx context.Context, room string, tracked map[seat]time.Time, now time.Time) error {
	var roster struct {
		Participants []struct {
			Identity string `json:"identity"`
		} `json:"participants"`
	}
	err := g.rpc(ctx, "ListParticipants", room, map[string]string{"room": room}, &roster)
	if err != nil {
		return err
	}
	results := make(chan error, len(roster.Participants))
	for _, p := range roster.Participants {
		m := seat{room, p.Identity}
		confirmed := tracked[m]
		delete(tracked, m)
		go func() {
			ok, err := g.admitted(ctx, access{seat: m})
			if ok && err == nil {
				g.leases.confirm(m, now)
				results <- nil
				return
			}
			if err != nil && now.Sub(confirmed) < maxUnconfirmed {
				results <- nil
				return
			}
			// A refused admission invalidates live media too. A socket close alone
			// does not end a WebRTC session.
			if err := g.rpc(ctx, "RemoveParticipant", room, m, nil); err != nil {
				results <- err
				return
			}
			g.removed.Add(1)
			results <- nil
		}()
	}
	for range roster.Participants {
		if err := <-results; err != nil {
			return err
		}
	}
	for m, confirmed := range tracked {
		// Keep the room in scope during setup and transient disconnects.
		if now.Sub(confirmed) >= 30*time.Second {
			g.leases.forget(m, confirmed)
		}
	}
	return nil
}

// The only path to a signaling socket registers its room before proxying. Poll
// only those rooms, even if the signaling socket has already disconnected.
func (g *gateway) inspect(ctx context.Context, now time.Time) error {
	rooms := make(map[string]map[seat]time.Time)
	for m, confirmed := range g.leases.snapshot() {
		if rooms[m.Room] == nil {
			rooms[m.Room] = map[seat]time.Time{}
		}
		rooms[m.Room][m] = confirmed
	}
	results := make(chan error, len(rooms))
	for room, members := range rooms {
		go func() { results <- g.inspectRoom(ctx, room, members, now) }()
	}
	for range rooms {
		select {
		case err := <-results:
			if err != nil {
				return err
			}
		case <-ctx.Done():
			return ctx.Err()
		}
	}
	return nil
}

func (g *gateway) watch(ctx context.Context) error {
	t := time.NewTicker(verifyEvery)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-t.C:
			// A delayed tick carries the scheduled instant, not actual time.
			now := time.Now()
			check, cancel := context.WithDeadline(ctx, now.Add(sweepTimeout))
			err := g.inspect(check, now)
			cancel()
			// Cannot verify the SFU roster or enforce a disconnect. Stop the
			// child rather than leave an uncontrolled room running.
			if err != nil {
				return err
			}
		}
	}
}

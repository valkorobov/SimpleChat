package server

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"sync/atomic"
	"time"

	"github.com/google/uuid"
	"simplechat/chat-read/shared"
)

type callSnapshot struct {
	audio, video bool
	until        time.Time
}
type calls struct {
	url                     string
	accounts, videoAccounts map[uuid.UUID]bool
	video                   bool
	state                   atomic.Pointer[callSnapshot]
}

func pilotList(value string) (map[uuid.UUID]bool, bool) {
	ids := map[uuid.UUID]bool{}
	for _, s := range strings.Split(value, ",") {
		raw := strings.TrimSpace(s)
		if raw == "" {
			continue
		}
		id, err := uuid.Parse(raw)
		if err != nil {
			return nil, false
		}
		ids[id] = true
	}
	return ids, true
}

func callPilot() *calls {
	if env("CALLS", "") != "1" {
		return nil
	}
	accounts, ok := pilotList(env("CALLS_ACCOUNTS", ""))
	url := env("CALLS_URL", "http://calls:8000")
	if !ok || !validOrigin(url, false) {
		return nil
	}
	videoAccounts, valid := pilotList(env("VIDEO_CALLS_ACCOUNTS", ""))
	return &calls{url: url, accounts: accounts, videoAccounts: videoAccounts, video: valid && env("VIDEO_CALLS", "") == "1"}
}

func (c *calls) allowed(account uuid.UUID, now time.Time) (bool, bool) {
	if c == nil {
		return false, false
	}
	s := c.state.Load()
	if s == nil || !s.audio || !now.Before(s.until) || len(c.accounts) > 0 && !c.accounts[account] {
		return false, false
	}
	return true, c.video && s.video && (len(c.videoAccounts) == 0 || c.videoAccounts[account])
}

func (c *calls) refresh(ctx context.Context, client *http.Client) bool {
	ctx, cancel := context.WithTimeout(ctx, time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, "GET", c.url+"/health", nil)
	if err != nil {
		return false
	}
	resp, err := client.Do(req)
	if err != nil {
		return false
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return false
	}
	var health struct {
		Service string `json:"service"`
		Audio   *bool  `json:"audio"`
		Video   *bool  `json:"video"`
	}
	rd := io.LimitReader(resp.Body, 4097)
	dec := json.NewDecoder(rd)
	dec.DisallowUnknownFields()
	if dec.Decode(&health) != nil || dec.Decode(new(any)) != io.EOF || health.Service != "calls" || health.Audio == nil || health.Video == nil {
		return false
	}
	c.state.Store(&callSnapshot{*health.Audio, *health.Video, time.Now().Add(15 * time.Second)})
	return true
}

func (c *calls) poll(ctx context.Context, mon *shared.Monitor) {
	if c == nil {
		return
	}
	// No credential, cookies or RPC client on this channel.
	client := newHTTP(1, 1, time.Second)
	defer client.CloseIdleConnections()
	for ctx.Err() == nil {
		if !c.refresh(ctx, client) {
			mon.Failure(ctx, "http.calls")
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(5 * time.Second):
		}
	}
}

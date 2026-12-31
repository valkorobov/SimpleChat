package rpc

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/http/httptrace"
	"strings"
	"sync"
	"time"

	"simplechat/chat-read/probe"
)

// The opt-in load probe only carries fixed stage names and numeric timings.
// No URL, client input, request identifiers or exception text is serialized.
type attemptsKey struct{}
type attempts struct {
	mu   sync.Mutex
	rows []string
}

func (c *Client) WithContext(r *http.Request) *http.Request {
	if !c.diagnostics && !c.probeFailures {
		return r
	}
	ctx := r.Context()
	if c.diagnostics {
		if values := r.Header.Values("X-Load-Trace"); len(values) == 1 {
			ctx = probe.WithTrace(ctx, values[0])
		}
	}
	if c.probeFailures {
		ctx = context.WithValue(ctx, attemptsKey{}, new(attempts))
	}
	return r.WithContext(ctx)
}

func failureHeader(ctx context.Context) string {
	log, _ := ctx.Value(attemptsKey{}).(*attempts)
	if log == nil {
		return ""
	}
	log.mu.Lock()
	defer log.mu.Unlock()
	if len(log.rows) == 0 {
		return "inbox"
	}
	return strings.Join(log.rows, ",")
}

func operation(path string) string {
	switch path {
	case "/internal/resolve":
		return "resolve"
	case "/internal/resolve-inbox":
		return "resolve_inbox"
	case "/internal/security-preview":
		return "preview"
	default:
		return "snapshot"
	}
}

func measureAttempt(ctx context.Context, path string) (context.Context, func(int, error)) {
	log, _ := ctx.Value(attemptsKey{}).(*attempts)
	if log == nil {
		return ctx, func(int, error) {}
	}
	start := time.Now()
	// Dial callbacks can run concurrently with cancellation or even after
	// return. Guard the attempt-local state and retain only the last stage.
	var mu sync.Mutex
	stage := "dispatch"
	var poolStart time.Time
	var poolUs int64
	advance := func(next string) {
		mu.Lock()
		defer mu.Unlock()
		if stage == "pool" {
			poolUs += time.Since(poolStart).Microseconds()
		}
		if next == "pool" {
			poolStart = time.Now()
		}
		stage = next
	}
	t := &httptrace.ClientTrace{
		GetConn:      func(string) { advance("pool") },
		DNSStart:     func(httptrace.DNSStartInfo) { advance("connect") },
		ConnectStart: func(string, string) { advance("connect") },
		GotConn:      func(httptrace.GotConnInfo) { advance("send") },
		WroteRequest: func(info httptrace.WroteRequestInfo) {
			if info.Err == nil {
				advance("headers")
			}
		},
	}
	return httptrace.WithClientTrace(ctx, t), func(status int, err error) {
		if status != 0 && err != nil {
			// A status is available only after all headers arrived.
			advance("body")
		}
		outcome := "response"
		var timeout net.Error
		switch {
		case err == nil:
			advance("complete")
		case errors.Is(err, context.Canceled):
			outcome = "cancelled"
		case errors.Is(err, context.DeadlineExceeded) || (errors.As(err, &timeout) && timeout.Timeout()):
			outcome = "timeout"
		default:
			outcome = "transport"
		}
		mu.Lock()
		defer mu.Unlock()
		if stage == "pool" {
			poolUs += time.Since(poolStart).Microseconds()
		}
		log.mu.Lock()
		defer log.mu.Unlock()
		log.rows = append(log.rows, fmt.Sprintf("%s/%s/%s/%d/%d/%d", operation(path), stage, outcome, status, poolUs, time.Since(start).Microseconds()))
		if len(log.rows) > 6 {
			log.rows = log.rows[1:]
		}
	}
}

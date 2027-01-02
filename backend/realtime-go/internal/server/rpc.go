package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"math/rand/v2"
	"net"
	"net/http"
	"net/http/httptrace"
	"time"

	"github.com/google/uuid"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/trace"
	"simplechat/chat-read/shared"
)

var (
	denied = errors.New("invalid ticket, session or frame")
	resync = errors.New("realtime unavailable")
)

type grant struct {
	Account    uuid.UUID `json:"account_id"`
	Session    uuid.UUID `json:"session_id"`
	Generation int64     `json:"generation"`
}

type rpc struct {
	cfg               Config
	mon               *shared.Monitor
	metrics           metrics
	stats             stats
	regular, pulses   *http.Client
	slots, pulseQueue chan struct{}
	active            *batches[grant]
	readers, renewals *batches[uuid.UUID]
}

func newHTTP(max, idle int, dial time.Duration) *http.Client {
	return &http.Client{Transport: &http.Transport{
		DialContext:     (&net.Dialer{Timeout: dial, KeepAlive: 30 * time.Second}).DialContext,
		MaxConnsPerHost: max, MaxIdleConnsPerHost: idle, MaxIdleConns: idle, IdleConnTimeout: 5 * time.Second,
		TLSHandshakeTimeout: dial, MaxResponseHeaderBytes: 32768,
	}, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
}

func newRPC(cfg Config, mon *shared.Monitor, m metrics) *rpc {
	r := &rpc{cfg: cfg, mon: mon, metrics: m, stats: cfg.stats, regular: newHTTP(100, 20, time.Second), pulses: newHTTP(32, 32, 500*time.Millisecond),
		slots: make(chan struct{}, 100), pulseQueue: make(chan struct{}, 512)}
	r.active = newBatches(r.valid, cfg.stats, "active", 0)
	r.readers = newBatches(r.members, cfg.stats, "readers", 0)
	r.renewals = newBatches(r.renew, cfg.stats, "", 500)
	return r
}

func (r *rpc) close() {
	r.active.work.Wait()
	r.readers.work.Wait()
	r.renewals.work.Wait()
	r.regular.CloseIdleConnections()
	r.pulses.CloseIdleConnections()
}

func (r *rpc) post(ctx context.Context, t target, method string, body any) ([]byte, error) {
	data, err := json.Marshal(body)
	if err != nil {
		return nil, resync
	}
	retry := method == "active" || method == "readers"
	measured := r.stats != nil && (retry || method == "consume")
	counter := method
	if method == "typing-peer" && r.cfg.access != nil {
		counter = "typing_peer"
		measured = true
	}
	prefix := "/internal/realtime/"
	budget := 4 * time.Second
	client := r.regular
	if t.name == "presence" {
		select {
		case r.pulseQueue <- struct{}{}:
			defer func() { <-r.pulseQueue }()
		default:
			return nil, resync
		}
		client = r.pulses
		prefix = "/internal/presence/"
		budget = 2 * time.Second
	}
	ctx, cancel := context.WithTimeout(ctx, budget)
	defer cancel()
	for attempt := 0; attempt < 2; attempt++ {
		if attempt > 0 {
			select {
			case <-ctx.Done():
				return nil, resync
			case <-time.After(50*time.Millisecond + time.Duration(rand.IntN(50000000))):
			}
			if measured {
				r.stats.add(counter+"_retries", 1)
			}
			r.mon.Retry(t.name)
		}
		if measured {
			r.stats.add(counter, 1)
		}
		if ids, ok := body.(activeRequest); ok {
			r.stats.add("active_ids", int64(len(ids.IDs)))
		}
		response, status, err := r.attempt(ctx, client, t, prefix+method, counter, data, measured)
		if err == nil {
			if status == http.StatusUnauthorized && method == "consume" {
				return nil, denied
			}
			if status == 200 || (method == "disconnect" && status == 204) {
				return response, nil
			}
		}
		if !retry || ctx.Err() != nil || (err == nil && status != 502 && status != 503 && status != 504) {
			break
		}
	}
	r.mon.Failure(ctx, "http."+t.name)
	return nil, resync
}

func (r *rpc) attempt(ctx context.Context, client *http.Client, t target, path, method string, data []byte, measured bool) ([]byte, int, error) {
	start := time.Now()
	if client == r.regular {
		select {
		case r.slots <- struct{}{}:
			defer func() { <-r.slots }()
		case <-ctx.Done():
			return nil, 0, ctx.Err()
		}
	}
	if measured {
		ctx = httptrace.WithClientTrace(ctx, &httptrace.ClientTrace{GotConn: func(httptrace.GotConnInfo) { r.stats.add(method+"_pool_us", elapsed(start)) }})
	}
	if r.mon != nil {
		var span trace.Span
		ctx, span = otel.Tracer("simplechat").Start(ctx, "POST "+path, trace.WithSpanKind(trace.SpanKindClient), trace.WithAttributes(
			attribute.String("server.address", t.name), attribute.String("http.request.method", "POST")))
		defer span.End()
	}
	req, err := http.NewRequestWithContext(ctx, "POST", t.url+path, bytes.NewReader(data))
	if err != nil {
		return nil, 0, err
	}
	req.GetBody = nil // Disable implicit replay of a ticket on stale connections.
	req.Header.Set("X-Internal-Token", t.key)
	req.Header.Set("Content-Type", "application/json")
	if r.mon != nil {
		propagation.TraceContext{}.Inject(ctx, propagation.HeaderCarrier(req.Header))
	}
	resp, err := client.Do(req)
	if err != nil {
		return nil, 0, err
	}
	defer resp.Body.Close()
	if r.mon != nil {
		span := trace.SpanFromContext(ctx)
		span.SetAttributes(attribute.Int("http.response.status_code", resp.StatusCode))
		if resp.StatusCode >= 500 {
			span.SetStatus(codes.Error, "")
		}
	}
	const maxSize = 8 << 20
	body, err := io.ReadAll(io.LimitReader(resp.Body, maxSize+1))
	if len(body) > maxSize {
		return nil, 0, nil
	}
	return body, resp.StatusCode, err
}

func (r *rpc) consume(ctx context.Context, ticket, client string) (grant, error) {
	if r.stats != nil {
		start := time.Now()
		defer func() { r.stats.add("consume_rpc_us", elapsed(start)) }()
	}
	raw, err := r.post(ctx, r.cfg.identity, "consume", map[string]string{"ticket": ticket, "client": client})
	var g grant
	if err == nil && (json.Unmarshal(raw, &g) != nil || g.Session == uuid.Nil || g.Account == uuid.Nil || g.Generation < 1) {
		err = resync
	}
	if err != nil {
		r.stats.add("consume_failures", 1)
		return grant{}, err
	}
	r.stats.add("consume_results", 1)
	return g, nil
}

type activeRequest struct {
	IDs []uuid.UUID `json:"ids"`
}

func (r *rpc) valid(ctx context.Context, _ uuid.UUID, requested set[grant]) (set[grant], error) {
	ids := make(set[uuid.UUID], len(requested))
	for g := range requested {
		ids[g.Session] = true
	}
	raw, err := r.post(ctx, r.cfg.session, "active", activeRequest{IDs: ids.slice()})
	var rows [][]json.RawMessage
	if err != nil || json.Unmarshal(raw, &rows) != nil || rows == nil {
		return nil, resync
	}
	result := make(set[grant], len(rows))
	for _, row := range rows {
		var g grant
		if len(row) != 3 || json.Unmarshal(row[0], &g.Account) != nil || g.Account == uuid.Nil ||
			json.Unmarshal(row[1], &g.Session) != nil || !ids[g.Session] ||
			json.Unmarshal(row[2], &g.Generation) != nil || g.Generation < 1 {
			return nil, resync
		}
		// Report the current generation, including after a rotation. Compare
		// the whole tuple, never just the session ID, when releasing a waiter.
		delete(ids, g.Session)
		result[g] = true
	}
	return result, nil
}

func (r *rpc) members(ctx context.Context, chat uuid.UUID, _ set[uuid.UUID]) (set[uuid.UUID], error) {
	raw, err := r.post(ctx, r.cfg.chat, "readers", map[string]uuid.UUID{"chat_id": chat})
	if err != nil {
		return nil, err
	}
	return parseIDs(raw)
}

func parseIDs(raw []byte) (set[uuid.UUID], error) {
	var ids []uuid.UUID
	if json.Unmarshal(raw, &ids) != nil || ids == nil {
		return nil, resync
	}
	result := make(set[uuid.UUID], len(ids))
	for _, id := range ids {
		if id == uuid.Nil {
			return nil, resync
		}
		result[id] = true
	}
	return result, nil
}

func (r *rpc) peer(ctx context.Context, author, chat, membership uuid.UUID) (uuid.UUID, error) {
	start := time.Now()
	defer func() { r.metrics.typingCheck.Record(ctx, time.Since(start).Seconds()) }()
	if r.cfg.access != nil {
		r.stats.add("typing_peer_checks", 1)
		defer func() { r.stats.add("typing_peer_rpc_us", elapsed(start)) }()
	}
	raw, err := r.post(ctx, r.cfg.typing, "typing-peer", map[string]uuid.UUID{"account_id": author, "chat_id": chat, "membership_id": membership})
	var id uuid.UUID
	if err != nil || json.Unmarshal(raw, &id) != nil {
		if r.cfg.access != nil {
			r.stats.add("typing_peer_failures", 1)
		}
		return uuid.Nil, resync
	}
	return id, nil
}

// CheckAccess verifies the configured credentials using random identifiers.
// Only the empty, authorized responses are valid for these probes.
func CheckAccess(ctx context.Context, c Config) error {
	r := newRPC(c, nil, instruments())
	defer r.close()
	chat := uuid.New()
	if readers, err := r.members(ctx, chat, nil); err != nil || len(readers) != 0 {
		return errors.New("readers check failed")
	}
	if c.typing.name != "" {
		probe, cancel := context.WithTimeout(ctx, typingBudget)
		defer cancel()
		raw, err := r.post(probe, c.typing, "typing-peer", map[string]uuid.UUID{"account_id": uuid.New(), "chat_id": chat, "membership_id": uuid.New()})
		if err != nil || !bytes.Equal(bytes.TrimSpace(raw), []byte("null")) {
			return errors.New("typing-peer check failed")
		}
	}
	return nil
}

func CheckActive(ctx context.Context, c Config) error {
	r := newRPC(c, nil, instruments())
	defer r.close()
	result, err := r.valid(ctx, uuid.Nil, set[grant]{{Session: uuid.New()}: true})
	if err != nil || len(result) != 0 {
		return errors.New("active check failed")
	}
	return nil
}

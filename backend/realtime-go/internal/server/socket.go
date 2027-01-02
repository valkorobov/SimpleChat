package server

import (
	"context"
	"encoding/json"
	jsonv2 "encoding/json/v2"
	"errors"
	"io"
	"net"
	"net/http"
	"strconv"
	"sync"
	"sync/atomic"
	"time"
	"unicode/utf8"

	"github.com/google/uuid"
	"github.com/gorilla/websocket"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/trace"
)

var (
	binaryTicket = errors.New("binary first frame")
	largeTicket  = errors.New("oversize first frame")
	disconnected = errors.New("peer disconnected")
)

const frameLimit = 4096
const writeLimit = 5 * time.Second

func clientType(r *http.Request, allowed string) string {
	clients, origins := r.Header.Values("X-SimpleChat-Client"), r.Header.Values("Origin")
	if len(clients) > 1 || len(origins) > 1 {
		return ""
	}
	if len(clients) == 1 {
		if clients[0] == "ios" {
			return "ios"
		}
		if clients[0] != "web" {
			return ""
		}
	} else if len(origins) == 0 {
		return "ios"
	}
	if len(origins) == 1 && origins[0] == allowed {
		return "web"
	}
	return ""
}

type socket struct {
	server              *Server
	rpc                 *rpc
	stats               stats
	metrics             metrics
	hub                 *hub
	wire                *websocket.Conn
	write               sync.Mutex
	ctx                 context.Context
	cancel              context.CancelCauseFunc
	grant               grant
	ready               atomic.Bool
	changes             *mailbox[signalKey, hint]
	pulse               *heartbeat
	typing              *typingRelay
	calls, video, rooms bool
}

func (s *Server) events(w http.ResponseWriter, r *http.Request) {
	// Python's WebSocket transport rejects multiple Origin fields before ASGI.
	if len(r.Header.Values("Origin")) > 1 {
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	client := clientType(r, s.cfg.WebOrigin)
	if client == "" {
		w.WriteHeader(http.StatusForbidden)
		return
	}
	s.mu.Lock()
	if s.closed {
		s.mu.Unlock()
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}
	s.sockets.Add(1)
	s.mu.Unlock()
	defer s.sockets.Done()
	upgrader := websocket.Upgrader{HandshakeTimeout: 5 * time.Second, CheckOrigin: func(req *http.Request) bool { return clientType(req, s.cfg.WebOrigin) == client }}
	wire, err := upgrader.Upgrade(w, r, nil)
	if err != nil {
		return
	}
	defer wire.Close()
	ctx, cancel := context.WithCancelCause(s.ctx)
	defer cancel(nil)
	query := r.URL.Query()
	enabled := func(key string) bool { vals := query[key]; return len(vals) > 0 && vals[len(vals)-1] == "1" }
	c := &socket{server: s, rpc: s.rpc, stats: s.cfg.stats, metrics: s.hub.metrics, hub: s.hub, ctx: ctx, cancel: cancel, wire: wire,
		changes: newBox[signalKey, hint](), calls: enabled("calls"), video: enabled("video"), rooms: s.cfg.groups && enabled("rooms")}
	if enabled("presence") {
		c.pulse = &heartbeat{rpc: s.rpc}
	}
	if enabled("typing") && !s.cfg.typingDisabled && s.cfg.typing.name != "" {
		c.typing = newTyping()
	}
	c.serve(client)
}

func (c *socket) readFrame(first bool) ([]byte, error) {
	typ, reader, err := c.wire.NextReader()
	if err != nil {
		return nil, err
	}
	if typ != websocket.TextMessage {
		if first {
			return nil, binaryTicket
		}
		return nil, denied
	}
	body, err := io.ReadAll(io.LimitReader(reader, frameLimit+1))
	if err != nil {
		return nil, err
	}
	if len(body) > frameLimit {
		if first {
			return nil, largeTicket
		}
		return nil, denied
	}
	return body, nil
}

func (c *socket) ticket() (string, error) {
	c.wire.SetReadDeadline(time.Now().Add(5 * time.Second))
	defer c.wire.SetReadDeadline(time.Time{})
	b, err := c.readFrame(true)
	if err != nil {
		return "", err
	}
	var v struct {
		Ticket string `json:"ticket"`
	}
	if jsonv2.Unmarshal(b, &v, jsonv2.RejectUnknownMembers(true)) != nil || v.Ticket == "" || utf8.RuneCountInString(v.Ticket) > 1024 {
		return "", denied
	}
	return v.Ticket, nil
}

func (c *socket) receive() {
	for c.ctx.Err() == nil {
		frame, err := c.readFrame(false)
		if err != nil {
			if err == denied {
				c.cancel(denied)
				return
			}
			if c.ctx.Err() == nil && c.pulse != nil && websocket.IsCloseError(err, websocket.CloseAbnormalClosure) {
				c.pulse.lost.Store(true)
			}
			c.cancel(disconnected)
			return
		}
		if !c.accept(frame) {
			c.cancel(denied)
			return
		}
	}
}

func (c *socket) accept(frame []byte) bool {
	var input struct {
		V          int        `json:"v"`
		Type       string     `json:"type"`
		Chat       *uuid.UUID `json:"chat_id"`
		Membership *uuid.UUID `json:"membership_id"`
		Active     *bool      `json:"active"`
	}
	if jsonv2.Unmarshal(frame, &input, jsonv2.RejectUnknownMembers(true)) != nil || input.V != 1 {
		return false
	}
	switch input.Type {
	case "pong":
		// Optional members (even null) are forbidden on pong.
		var fields map[string]json.RawMessage
		return c.pulse != nil && json.Unmarshal(frame, &fields) == nil && len(fields) == 2 && c.pulse.pong()
	case "typing":
		if c.typing == nil || !c.ready.Load() || input.Chat == nil || input.Membership == nil || input.Active == nil {
			return false
		}
		c.typing.submit(typingSignal{Chat: *input.Chat, Membership: *input.Membership, Active: input.Active}, c.metrics)
		return true
	}
	return false
}

func (c *socket) writeLocked(v any, deadline time.Time) error {
	if c.ctx.Err() != nil {
		return context.Cause(c.ctx)
	}
	c.wire.SetWriteDeadline(deadline)
	body, err := json.Marshal(v)
	if err != nil {
		return resync
	}
	if err = c.wire.WriteMessage(websocket.TextMessage, body); err != nil {
		return resync
	}
	return nil
}

func (c *socket) send(v any) error {
	deadline := time.Now().Add(writeLimit)
	c.write.Lock()
	defer c.write.Unlock()
	return c.writeLocked(v, deadline)
}

func (c *socket) closeSocket(err error) {
	code := websocket.CloseTryAgainLater
	var ne net.Error
	switch {
	case err == disconnected:
		return
	case err == denied:
		code = websocket.ClosePolicyViolation
	case err == binaryTicket:
		code = websocket.CloseUnsupportedData
	case err == largeTicket:
		code = websocket.CloseMessageTooBig
	case c.server.ctx.Err() != nil:
		code = websocket.CloseGoingAway
	case errors.As(err, &ne) && !ne.Timeout():
		return
	}
	if code == 1008 || code == 1013 {
		c.stats.add("close_"+strconv.Itoa(code), 1)
	}
	c.wire.WriteControl(websocket.CloseMessage, websocket.FormatCloseMessage(code, ""), time.Now().Add(time.Second))
}

func (c *socket) serve(client string) {
	ticket, err := c.ticket()
	if err != nil {
		c.closeSocket(err)
		return
	}
	var work sync.WaitGroup
	work.Go(c.receive)
	err = c.watch(ticket, client, &work)
	c.cancel(err)
	c.closeSocket(context.Cause(c.ctx))
	c.wire.Close()
	work.Wait()
	if c.pulse != nil {
		c.pulse.close()
	}
	if c.ready.Load() {
		c.stats.add("closed", 1)
	}
}

func (c *socket) watch(ticket, client string, work *sync.WaitGroup) error {
	g, err := c.rpc.consume(c.ctx, ticket, client)
	if err != nil {
		return err
	}
	c.grant = g
	if err = c.authorize(c.ctx, hint{}); err != nil {
		return err
	}
	if c.pulse != nil {
		c.pulse.open(c.ctx, g.Account)
	}
	if !c.hub.subscribe(c) {
		return resync
	}
	defer c.hub.unsubscribe(c)
	audio, video := c.server.cfg.calls.allowed(g.Account, time.Now())
	c.calls = c.calls && audio
	c.video = c.calls && c.video && video
	ready := map[string]any{"v": 1, "type": "ready"}
	for key, yes := range map[string]bool{"calls": c.calls, "video": c.video, "group_calls": c.rooms, "presence": c.pulse != nil, "typing": c.typing != nil} {
		if yes {
			ready[key] = true
		}
	}
	if err = c.send(ready); err != nil {
		return err
	}
	c.ready.Store(true)
	c.stats.add("opened", 1)
	if c.typing != nil {
		work.Go(c.publishTyping)
		work.Go(c.deliverTyping)
	}
	for c.ctx.Err() == nil {
		var msg hint
		select {
		case <-c.ctx.Done():
			return context.Cause(c.ctx)
		case <-c.changes.wake:
			msg = c.changes.pop()
			c.stats.add("dequeued", 1)
			c.stats.add("queue_us", elapsed(msg.queued))
		case <-time.After(2 * time.Second):
		}
		ctx := c.ctx
		if msg.parent.IsValid() {
			ctx = trace.ContextWithSpanContext(ctx, msg.parent)
		}
		if err = c.authorize(ctx, msg); err != nil {
			return err
		}
		if msg.kind != "" {
			if err = c.deliver(ctx, msg); err != nil {
				return err
			}
		}
		if c.pulse != nil {
			due, err := c.pulse.due(ctx, time.Now())
			if err != nil {
				return err
			}
			if due {
				if err = c.send(map[string]any{"v": 1, "type": "ping"}); err != nil {
					return err
				}
			}
		}
	}
	return context.Cause(c.ctx)
}

func (c *socket) authorize(ctx context.Context, msg hint) error {
	var key uuid.UUID
	if msg.listeners != 0 {
		key = msg.id
	}
	ok, err := c.rpc.active.checkGroup(ctx, key, c.grant, msg.listeners)
	if err != nil {
		return resync
	}
	if !ok {
		return denied
	}
	return nil
}

func (c *socket) deliver(ctx context.Context, msg hint) error {
	frame := map[string]any{"v": 1, "type": msg.kind}
	if msg.kind == "chat.changed" {
		allowed, err := c.rpc.readers.checkGroup(ctx, msg.id, c.grant.Account, msg.listeners)
		if err != nil {
			return resync
		}
		if !allowed {
			return nil
		}
		frame["chat_id"] = msg.id
		frame["last_event_seq"] = strconv.FormatInt(msg.seq, 10)
	} else if msg.id != c.grant.Account || msg.kind == "call.changed" && !c.calls || msg.kind == "room.changed" && !c.rooms || msg.kind == "presence.changed" && c.pulse == nil {
		return nil
	}
	if c.server.mon != nil {
		_, span := otel.Tracer("simplechat").Start(ctx, "websocket.send")
		defer span.End()
	}
	if err := c.send(frame); err != nil {
		return err
	}
	c.stats.add("sent", 1)
	c.metrics.sent.Add(ctx, 1)
	return nil
}

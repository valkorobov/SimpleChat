// Package shared is the in-process contract used by Chat Write. No HTTP
// request to Chat Read is needed to render an uncommitted message.
package shared

import (
	"context"

	"github.com/jackc/pgx/v5"

	"simplechat/chat-read/internal/observe"
	"simplechat/chat-read/internal/query"
	"simplechat/chat-read/internal/server"
)

type Monitor = observe.Monitor
type Resolver = server.Resolver
type Error = query.Error

func NewMonitor(ctx context.Context) (*Monitor, error) { return observe.NewService(ctx, "chat-write") }

func NewResolver(origin, token string, monitor *Monitor) (*Resolver, error) {
	return server.NewResolver(origin, token, monitor.Retry, monitor.Failure)
}

func Fail(status int, code string) error { return query.Fail(status, code) }

func Access(ctx context.Context, tx pgx.Tx, actor, chat string) (string, string, bool, bool, error) {
	return query.CurrentAccess(ctx, tx, actor, chat)
}

func MessageWithAccess(ctx context.Context, tx pgx.Tx, actor, chat, message, role string, group, blocked bool) (any, error) {
	return query.MessageWithAccess(ctx, tx, actor, chat, message, role, group, blocked)
}

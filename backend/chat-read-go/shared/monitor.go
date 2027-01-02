package shared

import (
	"context"

	"simplechat/chat-read/internal/observe"
)

// NewSessionMonitor uses the same bounded HTTP labels as the other Go services.
func NewSessionMonitor(ctx context.Context) (*Monitor, error) {
	return observe.NewService(ctx, "session")
}

// NewInboxMonitor records the public list route without query parameters.
func NewInboxMonitor(ctx context.Context) (*Monitor, error) {
	return observe.NewService(ctx, "inbox")
}

// NewNotificationsMonitor shares the HTTP metrics and enables the queue instruments.
func NewNotificationsMonitor(ctx context.Context) (*Monitor, error) {
	return observe.NewService(ctx, "notifications")
}

func NewProfileMonitor(ctx context.Context) (*Monitor, error) {
	return observe.NewService(ctx, "profile")
}

func NewPresenceMonitor(ctx context.Context) (*Monitor, error) {
	return observe.NewService(ctx, "presence")
}

func NewRealtimeMonitor(ctx context.Context) (*Monitor, error) {
	return observe.NewService(ctx, "realtime")
}

func NewMediaMonitor(ctx context.Context) (*Monitor, error) {
	return observe.NewService(ctx, "media")
}

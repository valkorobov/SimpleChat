package shared

import (
	"net/http"

	"simplechat/chat-read/internal/server"
)

type SessionRequest = server.SessionRequest

// ParseSession validates the public transport before any internal RPC.
func ParseSession(r *http.Request, origin string) (SessionRequest, error) {
	return server.ParseSession(r, origin)
}

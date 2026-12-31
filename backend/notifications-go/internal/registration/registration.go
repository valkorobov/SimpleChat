// Package registration owns passive per-session notification preferences and
// the private PushKit invitation routes. Device tokens never establish identity.
package registration

import (
	"context"
	"encoding/binary"
	"net/http"

	"github.com/jackc/pgx/v5"

	"simplechat/notifications/internal/core"
)

type handler struct{ *core.Service }

func Register(mux *http.ServeMux, s *core.Service) {
	h := handler{s}
	core.Handle(mux, "GET /v1/notifications/web", h.webStatus)
	core.Handle(mux, "PUT /v1/notifications/web", h.webBinding)
	core.Handle(mux, "DELETE /v1/notifications/web", h.webBinding)
	core.Handle(mux, "PUT /v1/notifications/device", h.device)
	core.Handle(mux, "DELETE /v1/notifications/device", h.device)
	core.Handle(mux, "PUT /v1/notifications/voip-device", h.voipDevice)
	core.Handle(mux, "DELETE /v1/notifications/voip-device", h.voipDevice)
	core.Handle(mux, "POST /internal/voip/verify", h.verify)
	core.Handle(mux, "POST /internal/voip/ring", h.ring)
}

func forbidden() *core.Error { return core.Fail(403, "forbidden") }

// Serialize token transfers, even for an address with no prior binding. The
// lock key and ordering match Python during a rollout. Revocation uses the
// session lock, so the generation must be checked again after acquiring it.
func (h handler) bind(ctx context.Context, actor core.Actor, digest []byte, write func(pgx.Tx) *core.Error) *core.Error {
	tx, err := h.DB.Begin(ctx)
	if err != nil {
		return core.Unavailable()
	}
	defer tx.Rollback(ctx)
	if digest != nil {
		key := int64(binary.BigEndian.Uint64(digest[:8]))
		if _, err := tx.Exec(ctx, "SELECT pg_advisory_xact_lock($1)", key); err != nil {
			return core.Unavailable()
		}
	}
	if err := core.Lock(ctx, tx, actor.Session); err != nil {
		return core.Unavailable()
	}
	allowed, err := h.Allowed(ctx, actor.Account, actor.Session, actor.Client, &actor.Generation)
	if err != nil {
		return core.Public(err)
	}
	if !allowed {
		return core.Fail(401, "unauthorized")
	}
	if failure := write(tx); failure != nil {
		return failure
	}
	if tx.Commit(ctx) != nil {
		return core.Unavailable()
	}
	return nil
}

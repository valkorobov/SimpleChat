package registration

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json/jsontext"
	"encoding/json/v2"
	"errors"
	"net/http"
	"sync"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"

	"simplechat/notifications/internal/core"
	"simplechat/notifications/internal/push"
)

func (h handler) verify(w http.ResponseWriter, r *http.Request) *core.Error {
	var body struct {
		Session *uuid.UUID `json:"session_id"`
		Secret  string     `json:"device_secret"`
	}
	if core.Decode(r, &body) != nil || body.Session == nil {
		return core.Invalid()
	}
	secret, ok := deviceSecret(body.Secret)
	if !ok {
		return core.Invalid()
	}
	sid := *body.Session
	digest := voipDigest(sid, secret)
	var id, account uuid.UUID
	var registered []byte
	ctx := r.Context()
	err := h.DB.QueryRow(ctx, `SELECT id,account_id,secret_digest FROM voip_devices
        WHERE session_id=$1`, sid).Scan(&id, &account, &registered)
	if errors.Is(err, pgx.ErrNoRows) {
		return forbidden()
	}
	if err != nil {
		return core.Unavailable()
	}
	if !hmac.Equal(registered, digest) {
		return forbidden()
	}
	// A dormant phone may hold an expired access token. The live session
	// and installation must both survive the round trip to Identity.
	live, err := h.Allowed(ctx, account, sid, "ios", nil)
	if err != nil {
		return core.Public(err)
	}
	if !live {
		return forbidden()
	}
	var present bool
	if err := h.DB.QueryRow(ctx, `SELECT EXISTS(SELECT 1 FROM voip_devices
        WHERE id=$1 AND secret_digest=$2)`, id, digest).Scan(&present); err != nil {
		return core.Unavailable()
	}
	if !present {
		return forbidden()
	}
	core.Write(w, 200, map[string]uuid.UUID{"session_id": sid, "account_id": account})
	return nil
}

type invitation struct {
	Account uuid.UUID      `json:"account_id"`
	Call    uuid.UUID      `json:"call_id"`
	Expires time.Time      `json:"expires_at"`
	Exclude []uuid.UUID    `json:"exclude_sessions"`
	Media   jsontext.Value `json:"requested_media"`
}

func (h handler) ring(w http.ResponseWriter, r *http.Request) *core.Error {
	var body invitation
	if core.Decode(r, &body) != nil || body.Account == uuid.Nil || body.Call == uuid.Nil ||
		body.Expires.IsZero() || body.Exclude == nil || len(body.Exclude) > 256 {
		return core.Invalid()
	}
	for _, id := range body.Exclude {
		if id == uuid.Nil {
			return core.Invalid()
		}
	}
	media := "audio"
	if body.Media != nil && (json.Unmarshal(body.Media, &media) != nil || (media != "audio" && media != "video")) {
		return core.Invalid()
	}
	if h.APNS != nil {
		if err := h.invite(r.Context(), body, media == "video", h.APNS); err != nil {
			return core.Unavailable()
		}
	}
	w.WriteHeader(http.StatusNoContent)
	return nil
}

type phone struct{ ID, Session uuid.UUID }

type voipSender interface {
	SendVoIP(context.Context, uuid.UUID, string, uuid.UUID, time.Time, bool) push.Outcome
}

// Calls are ephemeral. Page through the devices without queueing push jobs or
// retaining a PostgreSQL connection while waiting for Identity or APNs.
func (h handler) invite(ctx context.Context, call invitation, video bool, sender voipSender) error {
	var cursor *uuid.UUID
	for time.Now().Before(call.Expires) {
		rows, err := h.DB.Query(ctx, `SELECT id,session_id FROM voip_devices WHERE account_id=$1
            AND ciphertext IS NOT NULL AND NOT (session_id=ANY($2::uuid[]))
            AND ($3::uuid IS NULL OR id>$3) ORDER BY id LIMIT 16`, call.Account, call.Exclude, cursor)
		if err != nil {
			return err
		}
		devices, err := pgx.CollectRows(rows, pgx.RowToStructByPos[phone])
		if err != nil {
			return err
		}
		var wg sync.WaitGroup
		for _, d := range devices {
			wg.Go(func() {
				attempt, cancel := context.WithTimeout(ctx, 3*time.Second)
				defer cancel()
				h.ringPhone(attempt, call, d, video, sender)
			})
		}
		wg.Wait()
		if len(devices) < 16 {
			return nil
		}
		cursor = &devices[len(devices)-1].ID
	}
	return nil
}

func (h handler) ringPhone(ctx context.Context, call invitation, d phone, video bool, sender voipSender) {
	if live, err := h.Allowed(ctx, call.Account, d.Session, "ios", nil); err != nil || !live {
		return
	}
	marker := sha256.Sum256(append(d.ID[:], call.Call[:]...))
	var ciphertext []byte
	var registered time.Time
	err := h.DB.QueryRow(ctx, `UPDATE voip_devices SET last_ring=$1
        WHERE id=$2 AND account_id=$3 AND session_id=$4 AND ciphertext IS NOT NULL
        AND last_ring IS DISTINCT FROM $1 RETURNING ciphertext,registered_at`,
		marker[:], d.ID, call.Account, d.Session).Scan(&ciphertext, &registered)
	if err != nil || !time.Now().Before(call.Expires) {
		return
	}
	token, err := h.Open(ciphertext, append([]byte("voip:"), d.ID[:]...))
	if err != nil {
		return
	}
	outcome := sender.SendVoIP(ctx, uuid.New(), hex.EncodeToString(token), call.Call, call.Expires, video)
	if outcome.Invalid {
		// Keep the foreground credential and any concurrently refreshed token.
		_, _ = h.DB.Exec(ctx, `UPDATE voip_devices SET digest=NULL,ciphertext=NULL
            WHERE id=$1 AND registered_at=$2`, d.ID, registered)
	}
}

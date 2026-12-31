package registration

import (
	"bytes"
	"context"
	"crypto/ecdh"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json/jsontext"
	"encoding/json/v2"
	"net/http"
	"strings"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"

	"simplechat/notifications/internal/core"
)

func deviceToken(value string) ([]byte, bool) {
	if len(value) < 32 || len(value) > 512 {
		return nil, false
	}
	token, err := hex.DecodeString(value)
	return token, err == nil
}

func deviceSecret(value string) ([]byte, bool) {
	if len(value) != 64 || strings.ToLower(value) != value {
		return nil, false
	}
	secret, err := hex.DecodeString(value)
	return secret, err == nil
}

type preview struct {
	Version int            `json:"version"`
	Mode    string         `json:"mode"`
	Key     jsontext.Value `json:"public_key"`
}

// Legacy clients omit the object. A hidden v1 preview is a separate setting:
// this installation understands membership events even without a preview key.
func (p *preview) settings() (version *int, key []byte, ok bool) {
	if p == nil {
		return nil, nil, true
	}
	if p.Version != 1 {
		return nil, nil, false
	}
	if p.Mode == "hidden" && p.Key == nil {
		return &p.Version, nil, true
	}
	var encoded string
	if p.Mode != "full" || json.Unmarshal(p.Key, &encoded) != nil || len(encoded) != 88 {
		return nil, nil, false
	}
	raw, err := base64.StdEncoding.Strict().DecodeString(encoded)
	if err != nil || len(raw) != 65 || base64.StdEncoding.EncodeToString(raw) != encoded {
		return nil, nil, false
	}
	if _, err := ecdh.P256().NewPublicKey(raw); err != nil {
		return nil, nil, false
	}
	return &p.Version, raw, true
}

func (h handler) device(w http.ResponseWriter, r *http.Request) *core.Error {
	actor, failure := h.Auth(r)
	if failure != nil {
		return failure
	}
	var token, key, digest []byte
	var version *int
	if r.Method == http.MethodPut {
		var body struct {
			Token   string   `json:"token"`
			Preview *preview `json:"preview"`
		}
		if core.Decode(r, &body) != nil {
			return core.Invalid()
		}
		var ok bool
		if token, ok = deviceToken(body.Token); !ok {
			return core.Invalid()
		}
		if version, key, ok = body.Preview.settings(); !ok {
			return core.Invalid()
		}
		sum := sha256.Sum256(token)
		digest = sum[:]
	}
	return h.bindIOS(w, r, actor, digest, func(tx pgx.Tx) *core.Error {
		return h.saveDevice(r.Context(), tx, actor, token, digest, version, key)
	})
}

func (h handler) bindIOS(w http.ResponseWriter, r *http.Request, actor core.Actor, digest []byte, write func(pgx.Tx) *core.Error) *core.Error {
	if actor.Client != "ios" {
		return forbidden()
	}
	if digest != nil && h.APNS == nil {
		return core.Fail(503, "push_unavailable")
	}
	if failure := h.bind(r.Context(), actor, digest, write); failure != nil {
		return failure
	}
	w.WriteHeader(http.StatusNoContent)
	return nil
}

func (h handler) saveDevice(ctx context.Context, tx pgx.Tx, actor core.Actor, token, digest []byte, version *int, key []byte) *core.Error {
	rows, err := tx.Query(ctx, `SELECT id, session_id, digest FROM push_devices
        WHERE channel='apns' AND (session_id=$1 OR digest=$2)
        ORDER BY id FOR UPDATE`, actor.Session, digest)
	if err != nil {
		return core.Unavailable()
	}
	type binding struct {
		ID, Session uuid.UUID
		Digest      []byte
	}
	devices, err := pgx.CollectRows(rows, pgx.RowToStructByPos[binding])
	if err != nil {
		return core.Unavailable()
	}
	for _, d := range devices {
		if d.Session == actor.Session && bytes.Equal(d.Digest, digest) {
			// Keep the original bound_at and every queued job on retry.
			_, err := tx.Exec(ctx, `UPDATE push_devices SET registered_at=clock_timestamp(),
                preview_version=$2, preview_public_key=$3 WHERE id=$1`, d.ID, version, key)
			if err != nil {
				return core.Unavailable()
			}
			return nil
		}
		if _, err := tx.Exec(ctx, "DELETE FROM push_devices WHERE id=$1", d.ID); err != nil {
			return core.Unavailable()
		}
	}
	if token != nil {
		id := uuid.New()
		_, err = tx.Exec(ctx, `INSERT INTO push_devices
            (id,account_id,session_id,digest,ciphertext,preview_version,preview_public_key)
            VALUES ($1,$2,$3,$4,$5,$6,$7)`, id, actor.Account, actor.Session, digest, h.Seal(token, id[:]), version, key)
		if err != nil {
			return core.Unavailable()
		}
	}
	return nil
}

type voipRegistration struct {
	Token  jsontext.Value `json:"token"`
	Secret string         `json:"device_secret"`
}

func (v voipRegistration) credentials() (secret, token []byte, pending, ok bool) {
	secret, ok = deviceSecret(v.Secret)
	if !ok {
		return nil, nil, false, false
	}
	if v.Token == nil || v.Token.Kind() == 'n' {
		return secret, nil, v.Token == nil, true
	}
	var raw string
	if json.Unmarshal(v.Token, &raw) != nil {
		return nil, nil, false, false
	}
	token, ok = deviceToken(raw)
	return secret, token, false, ok
}

func (h handler) voipDevice(w http.ResponseWriter, r *http.Request) *core.Error {
	actor, failure := h.Auth(r)
	if failure != nil {
		return failure
	}
	var secret, token, digest []byte
	var pending bool
	if r.Method == http.MethodPut {
		var body voipRegistration
		if core.Decode(r, &body) != nil {
			return core.Invalid()
		}
		var ok bool
		if secret, token, pending, ok = body.credentials(); !ok {
			return core.Invalid()
		}
		if token != nil {
			sum := sha256.Sum256(append([]byte("voip-token:"), token...))
			digest = sum[:]
		}
	}
	return h.bindIOS(w, r, actor, digest, func(tx pgx.Tx) *core.Error {
		return h.saveVoIP(r.Context(), tx, actor, secret, token, digest, pending)
	})
}

func voipDigest(session uuid.UUID, secret []byte) []byte {
	sum := sha256.Sum256(append(append([]byte("voip-secret:"), session[:]...), secret...))
	return sum[:]
}

func (h handler) saveVoIP(ctx context.Context, tx pgx.Tx, actor core.Actor, secret, token, digest []byte, pending bool) *core.Error {
	rows, err := tx.Query(ctx, `SELECT id, session_id, secret_digest FROM voip_devices
        WHERE session_id=$1 OR digest=$2 ORDER BY id FOR UPDATE`, actor.Session, digest)
	if err != nil {
		return core.Unavailable()
	}
	type binding struct {
		ID, Session uuid.UUID
		Secret      []byte
	}
	devices, err := pgx.CollectRows(rows, pgx.RowToStructByPos[binding])
	if err != nil {
		return core.Unavailable()
	}
	var current *binding
	for _, d := range devices {
		if d.Session == actor.Session && secret != nil {
			current = &d
		} else if _, err := tx.Exec(ctx, "DELETE FROM voip_devices WHERE id=$1", d.ID); err != nil {
			return core.Unavailable()
		}
	}
	if secret == nil {
		return nil
	}
	verified := voipDigest(actor.Session, secret)
	if current != nil && pending && bytes.Equal(current.Secret, verified) {
		// Cold launch before PushKit's first callback. A null token instead of
		// an omitted field explicitly disables this installation's push.
		return nil
	}
	id := uuid.New()
	if current != nil {
		id = current.ID
	}
	var encrypted []byte
	if token != nil {
		encrypted = h.Seal(token, append([]byte("voip:"), id[:]...))
	}
	_, err = tx.Exec(ctx, `INSERT INTO voip_devices
        (id,account_id,session_id,secret_digest,digest,ciphertext)
        VALUES ($1,$2,$3,$4,$5,$6)
        ON CONFLICT (id) DO UPDATE SET registered_at=clock_timestamp(),
        secret_digest=excluded.secret_digest,digest=excluded.digest,ciphertext=excluded.ciphertext`,
		id, actor.Account, actor.Session, verified, digest, encrypted)
	if err != nil {
		return core.Unavailable()
	}
	return nil
}

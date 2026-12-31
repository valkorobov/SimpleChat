package rpc

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"time"

	"github.com/google/uuid"

	"simplechat/chat-read/shared"
)

// Match the FastAPI bool query parameter, including the last repeated value.
func savedParam(r *http.Request) (bool, bool) {
	values := r.URL.Query()["include_saved"]
	if len(values) == 0 {
		return false, true
	}
	switch strings.ToLower(values[len(values)-1]) {
	case "1", "true", "on", "t", "yes", "y":
		return true, true
	case "0", "false", "off", "f", "no", "n":
		return false, true
	default:
		return false, false
	}
}

// IncludeSaved may be used after Resolve, which validates the parameter.
func IncludeSaved(r *http.Request) bool {
	include, _ := savedParam(r)
	return include
}

type session struct {
	Account    string          `json:"account_id"`
	ID         string          `json:"session_id"`
	Client     string          `json:"client"`
	Generation *int            `json:"generation"`
	Activity   *time.Time      `json:"last_user_activity_at"`
	Expires    *time.Time      `json:"access_expires_at"`
	Created    *time.Time      `json:"created_at"`
	Revoked    json.RawMessage `json:"revoked_at"`
}

func (s session) account(input shared.SessionRequest) (uuid.UUID, bool) {
	id, err := uuid.Parse(s.Account)
	return id, err == nil && id.String() == s.Account && input.ExpectedID == s.ID &&
		input.Client == s.Client && s.Generation != nil && s.Activity != nil &&
		s.Expires != nil && s.Created != nil && string(s.Revoked) == "null"
}

func (c *Client) Resolve(r *http.Request) (uuid.UUID, json.RawMessage, *Error) {
	input, err := shared.ParseSession(r, c.webOrigin)
	if err != nil {
		var public *shared.Error
		if errors.As(err, &public) {
			return uuid.Nil, nil, &Error{Status: public.Status, Code: public.Code}
		}
		return uuid.Nil, nil, Unavailable(r.Context())
	}
	actor, preview, failure := c.authenticate(r.Context(), input)
	if failure != nil {
		return uuid.Nil, nil, failure
	}
	if _, valid := savedParam(r); !valid {
		return uuid.Nil, nil, &Error{Status: 422, Code: "invalid_request"}
	}
	if !c.combined {
		// Always bind this second read to the verified account, never to
		// parameters supplied by the caller.
		body, _ := json.Marshal(map[string]uuid.UUID{"account_id": actor})
		preview, failure = c.post(r.Context(), c.resolver, "/internal/security-preview", body, true, maxMetadata)
		if failure != nil {
			return uuid.Nil, nil, failure
		}
	}
	return actor, preview, nil
}

func (c *Client) authenticate(ctx context.Context, input shared.SessionRequest) (uuid.UUID, json.RawMessage, *Error) {
	body, err := json.Marshal(input)
	if err != nil {
		return uuid.Nil, nil, Unavailable(ctx)
	}
	path := "/internal/resolve"
	if c.combined {
		path += "-inbox"
	}
	data, failure := c.post(ctx, c.resolver, path, body, !input.Activity, maxMetadata)
	if failure != nil {
		return uuid.Nil, nil, failure
	}
	var reply struct {
		Session session         `json:"session"`
		Preview json.RawMessage `json:"preview"`
	}
	if c.combined {
		if json.Unmarshal(data, &reply) != nil || reply.Preview == nil {
			return uuid.Nil, nil, Unavailable(ctx)
		}
	} else if json.Unmarshal(data, &reply.Session) != nil {
		return uuid.Nil, nil, Unavailable(ctx)
	}
	actor, ok := reply.Session.account(input)
	if !ok {
		return uuid.Nil, nil, Unavailable(ctx)
	}
	return actor, reply.Preview, nil
}

package server

import (
	"net/http"
	"net/netip"
	"strings"

	"github.com/google/uuid"

	"simplechat/chat-read/internal/query"
)

const (
	accessCookie  = "__Host-sc-access"
	refreshCookie = "__Secure-sc-refresh"
)

var (
	invalidRequest = query.Fail(422, "invalid_request")
	invalidSession = query.Fail(401, "invalid_session")
	invalidClient  = query.Fail(403, "invalid_client")
)

type sessionRequest struct {
	AccessToken string  `json:"access_token"`
	Client      string  `json:"client"`
	ExpectedID  string  `json:"expected_id"`
	Activity    bool    `json:"activity"`
	IP          *string `json:"ip"`
}

// SessionRequest and ParseSession expose the same credentials policy to Inbox.
// Inbox uses a dedicated resolver which can also return the security preview.
type SessionRequest = sessionRequest

func ParseSession(r *http.Request, origin string) (SessionRequest, error) {
	return session(r, origin)
}

func identifier(s string) (string, error) {
	if uuid.Validate(s) != nil {
		return "", invalidRequest
	}
	id, err := uuid.Parse(s)
	if err != nil {
		return "", invalidRequest
	}
	return id.String(), nil
}

func session(r *http.Request, origin string) (sessionRequest, error) {
	req := sessionRequest{Client: r.Header.Get("X-SimpleChat-Client")}
	if req.Client != "web" && req.Client != "ios" {
		return req, invalidRequest
	}
	sessions := r.Header.Values("X-Session-Id")
	if len(sessions) > 0 {
		id, err := identifier(sessions[0])
		if err != nil {
			return req, err
		}
		req.ExpectedID = id
	}
	if len(r.Header.Values("X-SimpleChat-Client")) != 1 {
		return req, query.Fail(400, "invalid_client")
	}
	if err := checkTransport(r, req.Client, origin); err != nil {
		return req, err
	}
	token, err := accessToken(r, req.Client)
	if err != nil || len(sessions) > 1 {
		return req, invalidSession
	}
	if req.ExpectedID == "" {
		return req, query.Fail(400, "session_id_required")
	}
	req.AccessToken = token
	req.Activity = r.Header.Get("X-User-Activity") == "1"
	req.IP = peerIP(r.RemoteAddr)
	return req, nil
}

// This service receives connections from the gateway. Never accept a client-
// supplied forwarding header in place of the transport peer.
func peerIP(remoteAddr string) *string {
	addr, err := netip.ParseAddrPort(remoteAddr)
	if err != nil {
		return nil
	}
	ip := addr.Addr().WithZone("").String()
	return &ip
}

func checkTransport(r *http.Request, client, origin string) error {
	origins := r.Header.Values("Origin")
	if client == "ios" {
		if len(origins) > 0 || len(r.Header.Values("Sec-Fetch-Site")) > 0 ||
			len(r.CookiesNamed(accessCookie)) > 0 || len(r.CookiesNamed(refreshCookie)) > 0 {
			return invalidClient
		}
		return nil
	}
	if len(r.Header.Values("Authorization")) > 0 {
		return invalidClient
	}
	mutation := r.Method != http.MethodGet && r.Method != http.MethodHead && r.Method != http.MethodOptions
	if (mutation && len(origins) == 0) || len(origins) > 1 || (len(origins) == 1 && origins[0] != origin) {
		return query.Fail(403, "invalid_origin")
	}
	if mutation {
		csrf := r.Header.Values("X-CSRF-Protection")
		if len(csrf) != 1 || csrf[0] != "1" {
			return query.Fail(403, "invalid_csrf")
		}
	}
	return nil
}

func accessToken(r *http.Request, client string) (string, error) {
	var token string
	if client == "web" {
		if cookies := r.CookiesNamed(accessCookie); len(cookies) > 0 {
			token = cookies[len(cookies)-1].Value
		}
	} else {
		values := r.Header.Values("Authorization")
		if len(values) != 1 {
			return "", invalidSession
		}
		scheme, value, ok := strings.Cut(values[0], " ")
		if !ok || !strings.EqualFold(scheme, "bearer") {
			return "", invalidSession
		}
		token = value
	}
	if token == "" || len(token) > 128 {
		return "", invalidSession
	}
	return token, nil
}

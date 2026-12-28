package delivery

import (
	"net/http"
	"net/netip"
	"net/url"
	"strings"
)

const (
	accessCookie  = "__Host-sc-access"
	refreshCookie = "__Secure-sc-refresh"
)

var (
	invalidSession = &Error{"invalid_session", http.StatusUnauthorized}
	invalidClient  = &Error{"invalid_client", http.StatusForbidden}
	sessionMissing = &Error{"session_id_required", http.StatusBadRequest}
)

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

func sessionRequest(r *http.Request, q url.Values, attachment bool, origin string) (SessionRequest, error) {
	var req SessionRequest
	clients, sessions := r.Header.Values("X-SimpleChat-Client"), r.Header.Values("X-Session-Id")
	if len(clients) != 0 {
		req.Client = clients[0]
		if req.Client != "web" && req.Client != "ios" {
			return req, invalidRequest
		}
	} else if !attachment {
		return req, invalidRequest
	}
	if len(sessions) > 0 {
		id, err := identifier(sessions[0])
		if err != nil {
			return req, err
		}
		req.ExpectedID = id
	}

	// A browser's video element can't attach the custom session headers.
	// Each byte range must independently pass the same checks.
	playback := attachment && q.Has("playback_session")
	if playback {
		id, err := identifier(param(q, "playback_session", ""))
		if err != nil {
			return req, err
		}
		if len(clients) != 0 || len(sessions) != 0 ||
			r.Header.Get("Sec-Fetch-Site") != "same-origin" ||
			r.Header.Get("Sec-Fetch-Dest") != "video" ||
			(len(r.Header.Values("Origin")) != 0 && r.Header.Get("Origin") != origin) ||
			len(r.Header.Values("Authorization")) != 0 {
			return req, invalidClient
		}
		req.Client, req.ExpectedID = "web", id
	} else {
		if attachment && (len(clients) == 0 || len(sessions) != 1) {
			return req, sessionMissing
		}
		if len(clients) != 1 {
			return req, &Error{"invalid_client", http.StatusBadRequest}
		}
		if err := checkTransport(r, req.Client, origin); err != nil {
			return req, err
		}
	}

	token, err := accessToken(r, req.Client)
	if err != nil || len(sessions) > 1 {
		return req, invalidSession
	}
	if req.ExpectedID == "" {
		return req, sessionMissing
	}
	req.AccessToken = token
	req.Activity = !attachment && r.Header.Get("X-User-Activity") == "1"
	req.IP = peerIP(r.RemoteAddr)
	return req, nil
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
	if len(origins) > 1 || (len(origins) == 1 && origins[0] != origin) {
		return &Error{"invalid_origin", http.StatusForbidden}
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

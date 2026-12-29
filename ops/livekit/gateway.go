package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/http/httputil"
	"net/url"
	"regexp"
	"strings"
	"sync/atomic"
	"time"

	"github.com/golang-jwt/jwt/v5"
)

const apiPrefix = "/twirp/livekit.RoomService/"

var (
	uuid           = regexp.MustCompile(`^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$`)
	errUnavailable = errors.New("authorization service unavailable")
)

type seat struct {
	Room     string `json:"room"`
	Identity string `json:"identity"`
}

type access struct {
	seat
	Screen    bool `json:"screen"`
	Handshake bool `json:"handshake"`
}

type grant struct {
	jwt.RegisteredClaims
	Video struct {
		Room       string   `json:"room"`
		RoomJoin   bool     `json:"roomJoin"`
		CanPublish *bool    `json:"canPublish"`
		Sources    []string `json:"canPublishSources"`
	} `json:"video"`
}

type gateway struct {
	key, secret, gateSecret, origin       string
	sfu, calls                            string
	http                                  *http.Client
	leases                                *leases
	allowed, denied, unavailable, removed atomic.Uint64
}

func (g *gateway) verify(raw string) (access, bool) {
	var claim grant
	token, err := jwt.ParseWithClaims(raw, &claim, func(*jwt.Token) (any, error) {
		return []byte(g.secret), nil
	}, jwt.WithValidMethods([]string{"HS256"}), jwt.WithIssuer(g.key), jwt.WithExpirationRequired())
	if err != nil || !token.Valid || !claim.Video.RoomJoin || !uuid.MatchString(claim.Subject) ||
		!strings.HasPrefix(claim.Video.Room, "sc-") || !uuid.MatchString(claim.Video.Room[3:]) {
		return access{}, false
	}
	screen := len(claim.Video.Sources) == 0
	for _, src := range claim.Video.Sources {
		if src == "screen_share" || src == "screen_share_audio" {
			screen = true
		}
	}
	return access{
		seat:      seat{claim.Video.Room, claim.Subject},
		Screen:    screen && (claim.Video.CanPublish == nil || *claim.Video.CanPublish),
		Handshake: true,
	}, true
}

func (g *gateway) post(ctx context.Context, address, token string, input, result any) error {
	body, err := json.Marshal(input)
	if err != nil {
		return errUnavailable
	}
	r, err := http.NewRequestWithContext(ctx, http.MethodPost, address, bytes.NewReader(body))
	if err != nil {
		return errUnavailable
	}
	r.Header.Set("Authorization", "Bearer "+token)
	r.Header.Set("Content-Type", "application/json")
	resp, err := g.http.Do(r)
	if err != nil {
		return errUnavailable
	}
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusNotFound && strings.HasPrefix(address, g.sfu+apiPrefix) {
		// Twirp uses not_found for a participant/room removed between checks.
		var e struct {
			Code string `json:"code"`
		}
		if json.NewDecoder(io.LimitReader(resp.Body, 4096)).Decode(&e) == nil && e.Code == "not_found" {
			return nil
		}
	}
	if resp.StatusCode != http.StatusOK {
		return errUnavailable
	}
	if result != nil {
		if err := json.NewDecoder(io.LimitReader(resp.Body, 1<<20)).Decode(result); err != nil {
			return errUnavailable
		}
	}
	return nil
}

func (g *gateway) admitted(ctx context.Context, a access) (bool, error) {
	var reply struct {
		Allowed bool `json:"allowed"`
	}
	err := g.post(ctx, g.calls+"/internal/group-calls/admit", g.gateSecret, a, &reply)
	switch {
	case err != nil:
		g.unavailable.Add(1)
	case reply.Allowed:
		g.allowed.Add(1)
	default:
		g.denied.Add(1)
	}
	return reply.Allowed, err
}

func (g *gateway) proxy() http.Handler {
	upstream, _ := url.Parse(g.sfu)
	return &httputil.ReverseProxy{
		Rewrite: func(r *httputil.ProxyRequest) {
			r.SetURL(upstream)
			r.Out.Header.Del("Cookie")
			r.Out.Header.Del("Proxy-Authorization")
		},
		Transport: &http.Transport{ResponseHeaderTimeout: 8 * time.Second},
		// Never log the signaling URL (it contains a bearer token).
		ErrorLog:     log.New(io.Discard, "", 0),
		ErrorHandler: func(w http.ResponseWriter, _ *http.Request, _ error) { w.WriteHeader(http.StatusBadGateway) },
	}
}

func (g *gateway) admin() http.Handler {
	proxy := g.proxy()
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet && r.URL.Path == "/metrics" {
			w.Header().Set("Content-Type", "text/plain; version=0.0.4")
			fmt.Fprintf(w, "simplechat_sfu_admission_allowed_total %d\nsimplechat_sfu_admission_denied_total %d\nsimplechat_sfu_admission_unavailable_total %d\nsimplechat_sfu_watchdog_removals_total %d\n", g.allowed.Load(), g.denied.Load(), g.unavailable.Load(), g.removed.Load())
			return
		}
		if r.Method != http.MethodPost || !strings.HasPrefix(r.URL.Path, apiPrefix) || r.URL.RawPath != "" || strings.ContainsAny(strings.TrimPrefix(r.URL.Path, apiPrefix), "/.") {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		proxy.ServeHTTP(w, r)
	})
}

func (g *gateway) handler() http.Handler {
	proxy := g.proxy()
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		if r.Method != http.MethodGet || r.URL.RawPath != "" {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		switch r.URL.Path {
		case "/health":
			res, err := g.http.Get(g.sfu + "/")
			if err != nil {
				w.WriteHeader(http.StatusServiceUnavailable)
				return
			}
			defer res.Body.Close()
			w.WriteHeader(res.StatusCode)
			return
		case "/rtc", "/rtc/validate", "/rtc/v1", "/rtc/v1/validate":
		default:
			w.WriteHeader(http.StatusNotFound)
			return
		}
		if origin := r.Header.Get("Origin"); len(r.Header.Values("Origin")) > 1 || (origin != "" && origin != g.origin) {
			w.WriteHeader(http.StatusForbidden)
			return
		}
		q, err := url.ParseQuery(r.URL.RawQuery)
		if err != nil || len(q["access_token"]) > 1 || len(r.Header.Values("Authorization")) > 1 ||
			r.ContentLength != 0 || len(r.TransferEncoding) != 0 {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		raw := q.Get("access_token")
		if auth := r.Header.Get("Authorization"); auth != "" {
			if !strings.HasPrefix(auth, "Bearer ") || (raw != "" && raw != auth[7:]) {
				w.WriteHeader(http.StatusUnauthorized)
				return
			}
			raw = auth[7:]
		}
		a, ok := g.verify(raw)
		if !ok {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		now := time.Now()
		allowed, err := g.admitted(r.Context(), a)
		if err != nil {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		if !allowed {
			w.WriteHeader(http.StatusForbidden)
			return
		}
		// Use precisely the token validated above, independent of how the SDK sent it.
		q.Del("access_token")
		r.URL.RawQuery = q.Encode()
		r.Header.Set("Authorization", "Bearer "+raw)
		if !strings.HasSuffix(r.URL.Path, "/validate") {
			g.leases.confirm(a.seat, now)
		}
		proxy.ServeHTTP(w, r)
	})
}

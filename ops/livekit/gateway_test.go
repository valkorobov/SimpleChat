package main

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/golang-jwt/jwt/v5"
)

var who = seat{"sc-c5ab6e1d-3283-4ad0-865b-4906c4df4131", "094325d4-ca5a-446b-89ab-c3d07a2d70db"}

func fixture(t *testing.T, caller, server http.HandlerFunc) *gateway {
	t.Helper()
	g := &gateway{
		key: "test-only", secret: strings.Repeat("x", 32), gateSecret: strings.Repeat("g", 32),
		origin: "https://chat.test", http: &http.Client{Timeout: time.Second},
		leases: &leases{confirmed: map[seat]time.Time{}},
	}
	if caller != nil {
		s := httptest.NewServer(caller)
		t.Cleanup(s.Close)
		g.calls = s.URL
	}
	if server != nil {
		s := httptest.NewServer(server)
		t.Cleanup(s.Close)
		g.sfu = s.URL
	}
	return g
}

func (g *gateway) signed(t *testing.T, room, subject, issuer string, exp int64, video map[string]any) string {
	t.Helper()
	video["room"] = room
	token, err := jwt.NewWithClaims(jwt.SigningMethodHS256, jwt.MapClaims{
		"iss": issuer, "sub": subject, "video": video, "exp": exp,
	}).SignedString([]byte(g.secret))
	if err != nil {
		t.Fatal(err)
	}
	return token
}

func TestGrants(t *testing.T) {
	g := fixture(t, nil, nil)
	exp := time.Now().Unix() + 120
	for _, tc := range []struct {
		label         string
		video         map[string]any
		valid, screen bool
	}{
		{"no join", map[string]any{"roomAdmin": true}, false, false},
		{"microphone and camera", map[string]any{"roomJoin": true, "canPublishSources": []string{"camera", "microphone"}}, true, false},
		{"screen", map[string]any{"roomJoin": true, "canPublishSources": []string{"screen_share"}}, true, true},
		{"unrestricted", map[string]any{"roomJoin": true}, true, true},
		{"listen only", map[string]any{"roomJoin": true, "canPublish": false}, true, false},
	} {
		t.Run(tc.label, func(t *testing.T) {
			raw := g.signed(t, who.Room, who.Identity, g.key, exp, tc.video)
			value, ok := g.verify(raw)
			if ok != tc.valid || value.Screen != tc.screen || (ok && (value.seat != who || !value.Handshake)) {
				t.Fatal("unexpected admission")
			}
		})
	}
	valid := map[string]any{"roomJoin": true}
	for _, tok := range []string{
		g.signed(t, who.Room, who.Identity, g.key, 1, valid),
		g.signed(t, "wrong", who.Identity, g.key, exp, valid),
		g.signed(t, who.Room, "", g.key, exp, valid),
		g.signed(t, who.Room, who.Identity, "other", exp, valid),
		"not-a-jwt",
	} {
		if _, ok := g.verify(tok); ok {
			t.Fatal("accepted invalid token")
		}
	}
}

func TestReauthorizeEverySignal(t *testing.T) {
	var permit atomic.Bool
	var upstreamHits atomic.Int32
	g := fixture(t, func(w http.ResponseWriter, r *http.Request) {
		var a access
		if r.URL.Path != "/internal/group-calls/admit" || r.Header.Get("Authorization") != "Bearer "+strings.Repeat("g", 32) || json.NewDecoder(r.Body).Decode(&a) != nil || a.seat != who || !a.Screen || !a.Handshake {
			t.Error("admission contract mismatch")
		}
		json.NewEncoder(w).Encode(map[string]bool{"allowed": permit.Load()})
	}, func(w http.ResponseWriter, r *http.Request) {
		upstreamHits.Add(1)
		if r.Header.Get("Cookie") != "" || r.URL.Query().Has("access_token") || !strings.HasPrefix(r.Header.Get("Authorization"), "Bearer ") {
			t.Error("wrong credential handling")
		}
		w.WriteHeader(204)
	})
	token := g.signed(t, who.Room, who.Identity, g.key, time.Now().Unix()+60, map[string]any{"roomJoin": true})
	h := g.handler()
	for _, path := range []string{"/rtc", "/rtc/v1", "/rtc/validate", "/rtc/v1/validate"} {
		for _, tc := range []struct {
			allow  bool
			status int
		}{{true, 204}, {false, 403}} {
			permit.Store(tc.allow)
			w := httptest.NewRecorder()
			r := httptest.NewRequest("GET", path+"?access_token="+token+"&reconnect=1", nil)
			r.Header.Set("Origin", g.origin)
			r.Header.Set("Cookie", "must-not-forward")
			h.ServeHTTP(w, r)
			if w.Code != tc.status {
				t.Errorf("%s unexpected status %d", path, w.Code)
			}
		}
	}
	if upstreamHits.Load() != 4 || len(g.leases.snapshot()) != 1 {
		t.Error("signal was not tracked")
	}
	permit.Store(true)
	for _, tc := range []struct {
		path, header, origin string
		status               int
	}{
		{"/rtc", "Bearer " + token, g.origin, 204},
		{"/rtc?access_token=" + token, "Bearer another", "", 401},
		{"/rtc?access_token=" + token + "&access_token=" + token, "", "", 400},
		{"/rtc?access_token=" + token, "", "https://other.test", 403},
		{"/rtc", "Bearer invalid", "", 401},
		{"/rtc?access_token=invalid", "", "", 401},
		{"/twirp/livekit.RoomService/DeleteRoom", "Bearer " + token, "", 404},
		{"/rtc/other", "Bearer " + token, "", 404},
	} {
		r := httptest.NewRequest("GET", tc.path, nil)
		r.Header.Set("Origin", tc.origin)
		r.Header.Set("Authorization", tc.header)
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		if w.Code != tc.status {
			t.Errorf("want %d got %d", tc.status, w.Code)
		}
	}
}

func TestWatchdog(t *testing.T) {
	var status atomic.Int32
	var removed atomic.Int32
	var offline, rosterFailed atomic.Bool
	g := fixture(t, func(w http.ResponseWriter, r *http.Request) {
		var a access
		if json.NewDecoder(r.Body).Decode(&a) != nil || a.Handshake {
			t.Error("wrong watchdog check")
		}
		if status.Load() == 503 {
			w.WriteHeader(503)
			return
		}
		json.NewEncoder(w).Encode(map[string]bool{"allowed": status.Load() == 200})
	}, func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasPrefix(r.Header.Get("Authorization"), "Bearer ") {
			t.Error("missing RoomService auth")
		}
		switch r.URL.Path {
		case apiPrefix + "ListParticipants":
			if rosterFailed.Load() {
				w.WriteHeader(500)
				return
			}
			if offline.Load() {
				w.WriteHeader(404)
				w.Write([]byte(`{"code":"not_found"}`))
				return
			}
			json.NewEncoder(w).Encode(map[string]any{"participants": []seat{who}})
		case apiPrefix + "RemoveParticipant":
			var target seat
			if json.NewDecoder(r.Body).Decode(&target) != nil || target != who {
				t.Error("wrong target")
			}
			removed.Add(1)
			w.Write([]byte("{}"))
		default:
			t.Error("unexpected room API")
		}
	})
	ctx := context.Background()
	now := time.Now()
	g.leases.confirm(who, now.Add(-time.Minute))
	for _, step := range []struct {
		seconds       int
		status, count int32
	}{
		{0, 200, 0}, {1, 503, 0}, {14, 503, 0}, {15, 503, 1}, {21, 403, 2},
	} {
		status.Store(step.status)
		if err := g.inspect(ctx, now.Add(time.Duration(step.seconds)*time.Second)); err != nil || removed.Load() != step.count {
			t.Errorf("at %d seconds wanted %d removals, got %d, err %v", step.seconds, step.count, removed.Load(), err)
		}
	}
	rosterFailed.Store(true)
	if g.inspect(ctx, now) == nil {
		t.Fatal("watchdog should fail closed on missing roster")
	}
	rosterFailed.Store(false)
	offline.Store(true)
	if err := g.inspect(ctx, now.Add(31*time.Second)); err != nil || len(g.leases.snapshot()) != 0 {
		t.Error("did not release stale room")
	}
}

func TestTransientRosterFailureDoesNotStopMedia(t *testing.T) {
	var count atomic.Int32
	g := fixture(t, nil, func(w http.ResponseWriter, _ *http.Request) {
		if count.Add(1) < 3 {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		w.Write([]byte(`{"participants":[]}`))
	})
	g.leases.confirm(who, time.Now())
	ctx, cancel := context.WithTimeout(context.Background(), sweepTimeout)
	defer cancel()
	if err := g.inspect(ctx, time.Now()); err != nil || count.Load() != 3 {
		t.Error("transient roster failure was not recovered")
	}
	if maxUnconfirmed+2*sweepTimeout >= 30*time.Second {
		t.Error("revocation deadline too long")
	}
}

func TestNoPermissionOnOutage(t *testing.T) {
	g := fixture(t, func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(503) }, nil)
	token := g.signed(t, who.Room, who.Identity, g.key, time.Now().Unix()+60, map[string]any{"roomJoin": true})
	r := httptest.NewRequest("GET", "/rtc?access_token="+token, nil)
	w := httptest.NewRecorder()
	g.handler().ServeHTTP(w, r)
	if w.Code != 503 || len(g.leases.snapshot()) != 0 {
		t.Fatal("admitted without Calls")
	}
	r = httptest.NewRequest("POST", "/rtc", nil)
	w = httptest.NewRecorder()
	g.admin().ServeHTTP(w, r)
	if w.Code != 404 {
		t.Fatal("signaling exposed on control port")
	}
}

func TestPublicAndPrivateRoutes(t *testing.T) {
	g := fixture(t, nil, func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case apiPrefix + "ListRooms":
			w.WriteHeader(204)
		case "/":
			w.WriteHeader(200)
		default:
			t.Error("unexpected proxy route")
		}
	})
	public, admin := g.handler(), g.admin()
	for _, tc := range []struct {
		h            http.Handler
		method, path string
		status       int
	}{
		{public, "GET", "/health", 200},
		{public, "GET", "/metrics", 404},
		{public, "POST", apiPrefix + "ListRooms", 404},
		{admin, "POST", apiPrefix + "ListRooms", 204},
		{admin, "POST", apiPrefix + "../rtc", 404},
		{admin, "GET", "/rtc", 404},
		{admin, "GET", "/metrics", 200},
	} {
		w := httptest.NewRecorder()
		tc.h.ServeHTTP(w, httptest.NewRequest(tc.method, tc.path, nil))
		if w.Code != tc.status {
			t.Errorf("%s unexpected status %d", tc.path, w.Code)
		}
		if tc.path == "/metrics" && tc.status == 200 && !strings.Contains(w.Body.String(), "simplechat_sfu_admission_denied_total 0") {
			t.Error("missing access counters")
		}
	}
}

func TestReconnectKeepsItsOwnLease(t *testing.T) {
	g := fixture(t, nil, nil)
	now := time.Now()
	g.leases.confirm(who, now)
	g.leases.confirm(who, now.Add(time.Second))
	g.leases.forget(who, now)
	if len(g.leases.snapshot()) != 1 {
		t.Fatal("replaced connection lost")
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if g.watch(ctx) != context.Canceled {
		t.Fatal("watchdog ignored cancellation")
	}
}

func TestPrivateMediaProcess(t *testing.T) {
	g := fixture(t, nil, nil)
	t.Setenv("SIMPLECHAT_SFU_UDP_PORT", "17882")
	t.Setenv("SIMPLECHAT_SFU_TCP_PORT", "17881")
	t.Setenv("SIMPLECHAT_SFU_TURN_PORT", "17883")
	for _, ip := range []string{"127.0.0.1", "203.0.113.12"} {
		for _, relay := range []string{"0", "1"} {
			t.Setenv("SIMPLECHAT_SFU_NODE_IP", ip)
			t.Setenv("SIMPLECHAT_SFU_TURN", relay)
			child := g.livekit()
			if len(child.Args) != 1 || len(child.Env) != 1 || strings.Contains(child.Env[0], g.gateSecret) {
				t.Fatal("unnecessary credential in child environment")
			}
			var config struct {
				Bind []string `json:"bind_addresses"`
				Port int      `json:"port"`
				TURN *struct {
					Peers []string `json:"allow_restricted_peer_cidrs"`
				} `json:"turn"`
			}
			if json.Unmarshal([]byte(strings.TrimPrefix(child.Env[0], "LIVEKIT_CONFIG=")), &config) != nil || len(config.Bind) != 1 || config.Bind[0] != "127.0.0.1" || config.Port != 7885 {
				t.Fatal("raw signal or management endpoint would be exposed")
			}
			if (relay == "1") != (config.TURN != nil) {
				t.Error("wrong TURN setting")
			}
			if config.TURN != nil && (ip == "127.0.0.1") != (len(config.TURN.Peers) == 1) {
				t.Error("loopback exception must remain local")
			}
		}
	}
}

package main

import (
	"context"
	"encoding/json"
	"errors"
	"log"
	"net"
	"net/http"
	"os"
	"os/exec"
	"os/signal"
	"strconv"
	"syscall"
	"time"
)

func port(name string) int {
	value, err := strconv.Atoi(os.Getenv(name))
	if err != nil || value < 1024 || value > 65535 {
		log.Fatal("invalid port: ", name)
	}
	return value
}

func (g *gateway) livekit() *exec.Cmd {
	node := net.ParseIP(os.Getenv("SIMPLECHAT_SFU_NODE_IP"))
	if node == nil {
		log.Fatal("set SIMPLECHAT_SFU_NODE_IP to the advertised IP address")
	}
	config := map[string]any{
		"port": 7885, "bind_addresses": []string{"127.0.0.1"},
		"keys": map[string]string{g.key: g.secret},
		"rtc": map[string]any{
			"node_ip":                   node.String(),
			"enable_loopback_candidate": node.IsLoopback() && os.Getenv("SIMPLECHAT_SFU_TURN") == "1",
			"tcp_port":                  port("SIMPLECHAT_SFU_TCP_PORT"),
			"udp_port":                  port("SIMPLECHAT_SFU_UDP_PORT"),
		},
		"webhook":          map[string]any{"api_key": g.key, "urls": []string{g.calls + "/internal/group-calls/webhook"}},
		"token_revocation": map[string]any{"enabled": true, "ttl": "15m"},
		"room":             map[string]any{"empty_timeout": 60, "departure_timeout": 30, "max_participants": 8},
		"logging":          map[string]any{"level": "error"},
	}
	if os.Getenv("SIMPLECHAT_SFU_TURN") == "1" {
		turn := map[string]any{
			"enabled":        true,
			"udp_port":       port("SIMPLECHAT_SFU_TURN_PORT"),
			"bind_addresses": []string{"0.0.0.0"},
		}
		// In the local pilot both the TURN relay and SFU live in this container.
		// The embedded relay additionally confines peers to local SFU media ports.
		if node.String() == "127.0.0.1" {
			turn["allow_restricted_peer_cidrs"] = []string{"127.0.0.1/32"}
		}
		config["turn"] = turn
	}
	raw, err := json.Marshal(config)
	if err != nil {
		log.Fatal("cannot create LiveKit config")
	}
	cmd := exec.Command("/livekit-server")
	cmd.Env = []string{"LIVEKIT_CONFIG=" + string(raw)}
	// LiveKit diagnostics can contain signaling metadata. The parent emits
	// fixed failure reasons and exports aggregate counters on the private port.
	return cmd
}

func serve(addr string, handler http.Handler) error {
	server := http.Server{
		Addr: addr, Handler: handler,
		ReadHeaderTimeout: 5 * time.Second, IdleTimeout: 30 * time.Second,
		MaxHeaderBytes: 64 << 10,
	}
	return server.ListenAndServe()
}

func run() error {
	g := &gateway{
		key:        os.Getenv("SIMPLECHAT_LIVEKIT_KEY"),
		secret:     os.Getenv("SIMPLECHAT_LIVEKIT_SECRET"),
		gateSecret: os.Getenv("SIMPLECHAT_SFU_SECRET"),
		origin:     os.Getenv("SIMPLECHAT_WEB_ORIGIN"),
		sfu:        "http://127.0.0.1:7885", calls: "http://calls:8000",
		http:   &http.Client{Timeout: 1500 * time.Millisecond, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }},
		leases: &leases{confirmed: make(map[seat]time.Time)},
	}
	if g.key == "" || len(g.secret) < 32 || len(g.gateSecret) < 32 || g.gateSecret == g.secret || g.origin == "" {
		return errors.New("LiveKit needs two distinct secrets of at least 32 bytes, API key and web origin")
	}
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	child := g.livekit()
	if err := child.Start(); err != nil {
		return errors.New("cannot start LiveKit")
	}
	defer child.Process.Kill()
	stopped := make(chan string, 4)
	go func() { child.Wait(); stopped <- "LiveKit exited" }()
	go func() { serve(":8080", g.handler()); stopped <- "signal gateway exited" }()
	go func() { serve(":7880", g.admin()); stopped <- "LiveKit management listener exited" }()
	go func() {
		err := g.watch(ctx)
		stopped <- "SFU access enforcement failed: " + err.Error()
	}()
	select {
	case <-ctx.Done():
		return nil
	case reason := <-stopped:
		return errors.New(reason)
	}
}

func main() {
	if err := run(); err != nil {
		log.Fatal(err)
	}
}

package push

import (
	"bytes"
	"context"
	"crypto/ecdsa"
	"errors"
	"maps"
	"net"
	"net/http"
	"net/netip"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode"

	"github.com/google/uuid"
)

type Web struct {
	policy    Policy
	subject   string
	keys      map[string]*ecdsa.PrivateKey
	transport http.RoundTripper
}

func (w *Web) Policy() Policy {
	if w == nil {
		return Policy{}
	}
	return w.policy
}

func (w *Web) Close() {
	if w != nil {
		if t, ok := w.transport.(interface{ CloseIdleConnections() }); ok {
			t.CloseIdleConnections()
		}
	}
}

func publicKey(k *ecdsa.PrivateKey) string {
	raw, _ := k.PublicKey.Bytes() // signingKey already requires a valid P-256 key
	return b64.EncodeToString(raw)
}

func WebFromEnv() (*Web, error) {
	env := func(name string) string { return strings.TrimSpace(os.Getenv("SIMPLECHAT_WEB_PUSH_" + name)) }
	mode := env("MODE")
	if mode == "" || mode == "off" {
		return nil, nil
	}
	invalid := errors.New("invalid Web Push configuration")
	subject, dir := env("SUBJECT"), env("KEYS_DIR")
	if (mode != "on" && mode != "pilot") || !filepath.IsAbs(dir) ||
		strings.IndexFunc(subject, unicode.IsSpace) != -1 ||
		!regexp.MustCompile(`^(?:mailto:[^@]+@[^@]+|https://[a-zA-Z0-9.-]+(?:/.*)?)$`).MatchString(subject) {
		return nil, invalid
	}
	started, err := time.Parse(time.RFC3339Nano, env("ENABLED_SINCE"))
	if err != nil {
		return nil, invalid
	}
	policy := Policy{EnabledSince: &started, KeyID: env("KEY_ID")}
	if mode == "pilot" {
		policy.Accounts = make(map[uuid.UUID]bool)
		for part := range strings.SplitSeq(env("ACCOUNTS"), ",") {
			id, err := uuid.Parse(strings.TrimSpace(part))
			if err != nil {
				return nil, invalid
			}
			policy.Accounts[id] = true
		}
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		return nil, invalid
	}
	keys := make(map[string]*ecdsa.PrivateKey)
	validID := regexp.MustCompile(`^[A-Za-z0-9_-]{1,64}$`)
	for _, entry := range entries {
		name, ok := strings.CutSuffix(entry.Name(), ".pem")
		if !ok {
			continue
		}
		if !validID.MatchString(name) {
			return nil, invalid
		}
		key, err := signingKey(filepath.Join(dir, entry.Name()))
		if err != nil {
			return nil, err
		}
		keys[name] = key
	}
	if keys[policy.KeyID] == nil {
		return nil, invalid
	}
	policy.PublicKey = publicKey(keys[policy.KeyID])
	protocols := new(http.Protocols)
	protocols.SetHTTP1(true)
	return &Web{policy: policy, keys: keys, subject: subject, transport: &http.Transport{
		Protocols: protocols, DialContext: dialPush, DisableKeepAlives: true, DisableCompression: true,
	}}, nil
}

// Global unicast alone also includes shared, test, transition and reserved
// address space. Reject mixed DNS answers even if the preferred route is public.
var reserved = []netip.Prefix{
	netip.MustParsePrefix("0.0.0.0/8"), netip.MustParsePrefix("100.64.0.0/10"),
	netip.MustParsePrefix("192.0.0.0/24"), netip.MustParsePrefix("192.0.2.0/24"),
	netip.MustParsePrefix("198.18.0.0/15"), netip.MustParsePrefix("198.51.100.0/24"),
	netip.MustParsePrefix("203.0.113.0/24"), netip.MustParsePrefix("240.0.0.0/4"),
	netip.MustParsePrefix("::/96"), netip.MustParsePrefix("64:ff9b::/96"),
	netip.MustParsePrefix("64:ff9b:1::/48"), netip.MustParsePrefix("100::/64"),
	netip.MustParsePrefix("2001::/23"), netip.MustParsePrefix("2001:db8::/32"),
	netip.MustParsePrefix("2002::/16"), netip.MustParsePrefix("3fff::/20"),
	netip.MustParsePrefix("fec0::/10"),
}

func destination(addrs []netip.Addr) (netip.Addr, error) {
	var preferred netip.Addr
	for _, ip := range addrs {
		ip = ip.Unmap()
		if ip.Zone() != "" || !ip.IsGlobalUnicast() || ip.IsPrivate() {
			return netip.Addr{}, errSubscription
		}
		for _, network := range reserved {
			if network.Contains(ip) {
				return netip.Addr{}, errSubscription
			}
		}
		if !preferred.IsValid() || (ip.Is4() && preferred.Is6()) {
			preferred = ip
		}
	}
	if !preferred.IsValid() {
		return netip.Addr{}, errors.New("unresolved push service")
	}
	return preferred, nil
}

func dialPush(ctx context.Context, network, addr string) (net.Conn, error) {
	host, port, err := net.SplitHostPort(addr)
	if err != nil || port != "443" {
		return nil, errSubscription
	}
	addrs, err := net.DefaultResolver.LookupNetIP(ctx, "ip", host)
	if err != nil {
		return nil, err
	}
	ip, err := destination(addrs)
	if err != nil {
		return nil, err
	}
	// Pin the vetted address for this socket. The transport still sends the
	// original hostname in TLS SNI and verifies the provider's certificate.
	return new(net.Dialer).DialContext(ctx, network, net.JoinHostPort(ip.String(), port))
}

func retryAfter(value string, now time.Time) int {
	if len(value) <= 10 {
		if n, err := strconv.ParseUint(value, 10, 64); err == nil {
			return int(min(n, 86400))
		}
	}
	then, err := http.ParseTime(value)
	if err != nil || !then.After(now) {
		return 0
	}
	return min(86400, int(then.Sub(now)/time.Second)+1)
}

func webBody(payload Payload) ([]byte, error) {
	const budget = 3993 // 4096 minus header, delimiter and GCM tag
	raw, err := compact(payload)
	if err == nil && len(raw) > budget {
		neutral := maps.Clone(payload)
		delete(neutral, "title")
		delete(neutral, "body")
		raw, err = compact(neutral)
	}
	if err != nil || len(raw) > budget {
		return nil, errPayload
	}
	return raw, nil
}

func (w *Web) Send(ctx context.Context, sub Subscription, keyID string, payload Payload, ttl int) Outcome {
	key := w.keys[keyID]
	if key == nil {
		return Outcome{Error: "web_authorization"}
	}
	if ttl <= 0 {
		return Outcome{Error: "web_expired"}
	}
	invalid := Outcome{Error: "web_invalid_request"}
	if !sub.validEndpoint() {
		return invalid
	}
	raw, err := webBody(payload)
	if err != nil {
		return invalid
	}
	body, err := encrypt(sub, raw)
	if err != nil {
		return invalid
	}
	ctx, cancel := context.WithTimeout(ctx, 8*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, sub.Endpoint, bytes.NewReader(body))
	if err != nil {
		return invalid
	}
	host := req.URL.Host
	token, err := jwt(key, "", Payload{"aud": "https://" + host, "exp": time.Now().Unix() + 3600, "sub": w.subject})
	if err != nil {
		return invalid
	}
	req.Header.Set("Authorization", "vapid t="+token+", k="+publicKey(key))
	req.Header.Set("Content-Type", "application/octet-stream")
	req.Header.Set("Content-Encoding", "aes128gcm")
	req.Header.Set("TTL", strconv.Itoa(min(ttl, 300)))
	if payload["kind"] == "incoming_call" {
		req.Header.Set("Urgency", "high")
	}
	// One RoundTrip. Never follow a redirect with subscription information.
	resp, err := w.transport.RoundTrip(req)
	if errors.Is(err, errSubscription) {
		return invalid
	}
	if err != nil {
		return Outcome{Error: "web_transport", Retry: true}
	}
	defer resp.Body.Close()
	status := resp.StatusCode
	switch {
	case status >= 200 && status < 300:
		return Outcome{}
	case status == 410 || (status == 404 && !strings.HasSuffix(host, ".push.apple.com")):
		return Outcome{Error: "web_unsubscribed", Invalid: true}
	case status == 401 || status == 403:
		return Outcome{Error: "web_authorization"}
	}
	out := Outcome{Error: "web_" + strconv.Itoa(status)}
	if status == 408 || status == 429 || (status >= 500 && status < 600) {
		out.Retry = true
		out.MinimumDelay = retryAfter(resp.Header.Get("Retry-After"), time.Now())
	}
	return out
}

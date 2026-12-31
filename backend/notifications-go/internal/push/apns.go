package push

import (
	"bytes"
	"context"
	"crypto/ecdsa"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"sync"
	"time"

	"github.com/google/uuid"
)

const maxAPNS = 4096

type APNS struct {
	host, topic, teamID, keyID string
	key                        *ecdsa.PrivateKey
	transport                  http.RoundTripper
	mu                         sync.Mutex
	issued                     int64
	bearer                     string
}

func APNSFromEnv() (*APNS, error) {
	env := os.Getenv("SIMPLECHAT_APNS_ENVIRONMENT")
	team := os.Getenv("SIMPLECHAT_APNS_TEAM_ID")
	kid := os.Getenv("SIMPLECHAT_APNS_KEY_ID")
	topic := os.Getenv("SIMPLECHAT_APNS_BUNDLE_ID")
	path := os.Getenv("SIMPLECHAT_APNS_KEY_FILE")
	if env == "" && team == "" && kid == "" && topic == "" && path == "" {
		return nil, nil
	}
	host := map[string]string{"production": "api.push.apple.com", "sandbox": "api.sandbox.push.apple.com"}[env]
	id := regexp.MustCompile(`^[A-Z0-9]{10}$`)
	if host == "" || !id.MatchString(team) || !id.MatchString(kid) ||
		!regexp.MustCompile(`^[A-Za-z0-9.-]{1,255}$`).MatchString(topic) || !filepath.IsAbs(path) {
		return nil, errors.New("invalid APNs configuration")
	}
	key, err := signingKey(path)
	if err != nil {
		return nil, err
	}
	protocols := new(http.Protocols)
	protocols.SetHTTP2(true)
	return &APNS{
		host: host, topic: topic, teamID: team, keyID: kid, key: key,
		transport: &http.Transport{Protocols: protocols, DisableCompression: true, IdleConnTimeout: 90 * time.Second},
	}, nil
}

func (a *APNS) Close() {
	if a != nil {
		if t, ok := a.transport.(interface{ CloseIdleConnections() }); ok {
			t.CloseIdleConnections()
		}
	}
}

func (a *APNS) token(now int64) (string, error) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.bearer == "" || now-a.issued >= 2700 {
		token, err := jwt(a.key, a.keyID, Payload{"iss": a.teamID, "iat": now})
		if err != nil {
			return "", err
		}
		a.bearer, a.issued = token, now
	}
	return a.bearer, nil
}

func (a *APNS) Send(ctx context.Context, job uuid.UUID, token string, payload Payload) Outcome {
	return a.send(ctx, job, token, payload, "alert", "", 0)
}

func (a *APNS) SendVoIP(ctx context.Context, id uuid.UUID, token string, call uuid.UUID, expires time.Time, video bool) Outcome {
	// Match datetime.isoformat() in the PushKit invitation contract.
	format := "2006-01-02T15:04:05-07:00"
	if expires.Nanosecond() >= 1000 {
		format = "2006-01-02T15:04:05.000000-07:00"
	}
	data := Payload{"aps": Payload{}, "call_id": call.String(), "expires_at": expires.UTC().Format(format)}
	if video {
		data["requested_media"] = "video"
	}
	return a.send(ctx, id, token, data, "voip", ".voip", 0)
}

func (a *APNS) SendAdmission(ctx context.Context, id uuid.UUID, token string, until int64, alert bool) Outcome {
	now := time.Now().Unix()
	// An expired admission must end the activity rather than revive it.
	status, event, expiry := "ended", "end", int64(0)
	if until > now {
		status, event, expiry = "approved", "update", until
	}
	deadline := max(until, now)
	aps := Payload{"timestamp": now, "event": event, "stale-date": deadline,
		"content-state": Payload{"status": status, "expiresAt": deadline}}
	if until <= now {
		aps["dismissal-date"] = now - 1
	} else if alert {
		aps["alert"] = Payload{"title": "SimpleChat", "body": "Вход в звонок разрешён"}
	}
	return a.send(ctx, id, token, Payload{"aps": aps}, "liveactivity", ".push-type.liveactivity", expiry)
}

var deviceToken = regexp.MustCompile(`^(?:[a-fA-F0-9]{2}){16,256}$`)

func (a *APNS) send(ctx context.Context, id uuid.UUID, token string, payload Payload, kind, suffix string, expiry int64) Outcome {
	body, err := compact(payload)
	if err != nil || len(body) > maxAPNS || !deviceToken.MatchString(token) {
		return Outcome{Error: "invalid_payload"}
	}
	bearer, err := a.token(time.Now().Unix())
	if err != nil {
		return Outcome{Error: "provider_unavailable", Retry: true}
	}
	ctx, cancel := context.WithTimeout(ctx, 8*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, "https://"+a.host+"/3/device/"+token, bytes.NewReader(body))
	if err != nil {
		return Outcome{Error: "invalid_payload"}
	}
	req.Header.Set("Authorization", "bearer "+bearer)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("apns-id", id.String())
	req.Header.Set("apns-topic", a.topic+suffix)
	req.Header.Set("apns-push-type", kind)
	req.Header.Set("apns-priority", "10")
	req.Header.Set("apns-expiration", strconv.FormatInt(expiry, 10))
	resp, err := a.transport.RoundTrip(req)
	if err != nil {
		return Outcome{Error: "transport", Retry: true}
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(io.LimitReader(resp.Body, 4096))
	if err != nil {
		return Outcome{Error: "transport", Retry: true}
	}
	status := resp.StatusCode
	if status == 200 {
		return Outcome{}
	}
	var reply struct {
		Reason string `json:"reason"`
	}
	if json.Unmarshal(data, &reply) != nil {
		reply.Reason = ""
	}
	if status == 410 || (status == 400 && (reply.Reason == "BadDeviceToken" || reply.Reason == "DeviceTokenNotForTopic")) {
		return Outcome{Error: "invalid_token", Invalid: true}
	}
	if status == 403 && reply.Reason == "ExpiredProviderToken" {
		a.mu.Lock()
		// A delayed rejection must not expire a newer cached JWT.
		if a.bearer == bearer {
			a.bearer = ""
		}
		a.mu.Unlock()
		return Outcome{Error: "expired_provider_token", Retry: true}
	}
	result := Outcome{Error: "apns_" + strconv.Itoa(status), Retry: status == 429 || status >= 500}
	if status >= 500 {
		result.MinimumDelay = 900
	}
	return result
}

// Package push creates device-specific notifications from authorized projections
// and delivers them without logging provider URLs, credentials or message text.
package push

import (
	"bytes"
	"crypto/ecdh"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"errors"
	"net/url"
	"os"
	"regexp"
	"strings"
	"time"

	"github.com/google/uuid"
)

type Payload = map[string]any

// Error is a bounded local code. It may be persisted even for a rejected request.
type Outcome struct {
	Error          string
	Retry, Invalid bool
	MinimumDelay   int
}

type Policy struct {
	KeyID, PublicKey string
	EnabledSince     *time.Time
	Accounts         map[uuid.UUID]bool
}

func (p Policy) Allows(account uuid.UUID, created *time.Time) bool {
	return p.EnabledSince != nil && (p.Accounts == nil || p.Accounts[account]) &&
		(created == nil || !created.Before(*p.EnabledSince))
}

var (
	errSubscription = errors.New("invalid push subscription")
	errPayload      = errors.New("invalid push payload")
	errSigningKey   = errors.New("invalid P-256 signing key")
	provider        = regexp.MustCompile(`^https://(?:fcm\.googleapis\.com|updates\.push\.services\.mozilla\.com|(?:[a-z0-9-]+\.)?web\.push\.apple\.com|(?:[a-z0-9-]+\.){1,3}notify\.windows\.com)/[^?#][^#]*$`)
	address         = regexp.MustCompile(`^[!-~]+$`)
	b64             = base64.RawURLEncoding.Strict()
)

type Subscription struct {
	Endpoint, P256dh, Auth string
}

func (s Subscription) String() string { return "[push subscription]" }

func (s Subscription) keys() (*ecdh.PublicKey, []byte, error) {
	if len(s.P256dh) != 87 || len(s.Auth) != 22 {
		return nil, nil, errSubscription
	}
	point, err := b64.DecodeString(s.P256dh)
	if err != nil {
		return nil, nil, errSubscription
	}
	pk, err := ecdh.P256().NewPublicKey(point)
	if err != nil {
		return nil, nil, errSubscription
	}
	secret, err := b64.DecodeString(s.Auth)
	if err != nil || len(secret) != 16 {
		return nil, nil, errSubscription
	}
	return pk, secret, nil
}

func (s Subscription) validEndpoint() bool {
	if len(s.Endpoint) > 2048 || !address.MatchString(s.Endpoint) || !provider.MatchString(s.Endpoint) ||
		strings.Contains(s.Endpoint, "\\") {
		return false
	}
	_, err := url.Parse(s.Endpoint)
	return err == nil
}

func (s Subscription) Validate() error {
	if !s.validEndpoint() {
		return errSubscription
	}
	_, _, err := s.keys()
	return err
}

func (s Subscription) Encode() []byte {
	data, _ := compact([]string{s.Endpoint, s.P256dh, s.Auth})
	return data
}

func DecodeSubscription(data []byte) (Subscription, error) {
	var values []string
	if json.Unmarshal(data, &values) != nil || len(values) != 3 {
		return Subscription{}, errSubscription
	}
	s := Subscription{values[0], values[1], values[2]}
	if err := s.Validate(); err != nil {
		return Subscription{}, err
	}
	return s, nil
}

func (s Subscription) Digest() []byte {
	sum := sha256.Sum256([]byte("web:" + s.Endpoint))
	return sum[:]
}

func compact(value any) ([]byte, error) {
	var buf bytes.Buffer
	encoder := json.NewEncoder(&buf)
	encoder.SetEscapeHTML(false)
	if err := encoder.Encode(value); err != nil {
		return nil, errPayload
	}
	return bytes.TrimSuffix(buf.Bytes(), []byte{'\n'}), nil
}

func signingKey(path string) (*ecdsa.PrivateKey, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, errSigningKey
	}
	block, _ := pem.Decode(data)
	if block == nil {
		return nil, errSigningKey
	}
	var key *ecdsa.PrivateKey
	switch block.Type {
	case "PRIVATE KEY":
		raw, err := x509.ParsePKCS8PrivateKey(block.Bytes)
		if err != nil {
			return nil, errSigningKey
		}
		key, _ = raw.(*ecdsa.PrivateKey)
	case "EC PRIVATE KEY":
		key, err = x509.ParseECPrivateKey(block.Bytes)
		if err != nil {
			return nil, errSigningKey
		}
	}
	if key == nil || key.Curve != elliptic.P256() {
		return nil, errSigningKey
	}
	return key, nil
}

// APNs and VAPID use ES256 with JOSE's fixed-width R || S signature.
func jwt(key *ecdsa.PrivateKey, kid string, claims Payload) (string, error) {
	header := map[string]string{"typ": "JWT", "alg": "ES256"}
	if kid != "" {
		header["kid"] = kid
	}
	h, _ := json.Marshal(header)
	c, err := json.Marshal(claims)
	if err != nil {
		return "", errPayload
	}
	data := b64.EncodeToString(h) + "." + b64.EncodeToString(c)
	digest := sha256.Sum256([]byte(data))
	r, s, err := ecdsa.Sign(rand.Reader, key, digest[:])
	if err != nil {
		return "", errSigningKey
	}
	var raw [64]byte
	r.FillBytes(raw[:32])
	s.FillBytes(raw[32:])
	return data + "." + b64.EncodeToString(raw[:]), nil
}

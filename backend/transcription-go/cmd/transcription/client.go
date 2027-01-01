package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"mime/multipart"
	"net"
	"net/http"
	"net/textproto"
	"regexp"
	"strings"
	"time"
	"unicode/utf8"
)

const (
	rpcPrefix  = "/internal/transcription/"
	rpcTimeout = 5 * time.Second
	maxAudio   = 4 << 20
	maxText    = 64 << 10
)

type lease struct {
	JobID string `json:"job_id"`
	Token string `json:"lease"`
}

type outcome struct {
	Text  *string `json:"text,omitempty"`
	Error string  `json:"error,omitempty"`
}

var (
	uuid        = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
	temporary   = outcome{Error: "temporary"}
	invalid     = outcome{Error: "invalid"}
	unavailable = errors.New("RPC unavailable")
)

type client struct {
	http                  *http.Client
	chat, files, asr      string
	chatToken, filesToken string
}

func newClient(chatToken, filesToken string) *client {
	return &client{
		http: &http.Client{
			Transport: &http.Transport{
				// No ambient proxies, no compression of untrusted data.
				DialContext:        (&net.Dialer{Timeout: 2 * time.Second}).DialContext,
				DisableCompression: true,
				IdleConnTimeout:    4 * time.Second,
			},
			CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
		},
		chat:      "http://chat:8000" + rpcPrefix,
		files:     "http://file-delivery:8000" + rpcPrefix,
		asr:       "http://127.0.0.1:8765",
		chatToken: chatToken, filesToken: filesToken,
	}
}

func (c *client) post(ctx context.Context, address, token string, data any) (*http.Response, error) {
	body, err := json.Marshal(data)
	if err != nil {
		return nil, unavailable
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, address, bytes.NewReader(body))
	if err != nil {
		return nil, unavailable
	}
	req.Header.Set("X-Internal-Token", token)
	req.Header.Set("Content-Type", "application/json")
	return c.http.Do(req)
}

func decode(r io.Reader, limit int64, v any) bool {
	b, err := io.ReadAll(io.LimitReader(r, limit+1))
	return err == nil && int64(len(b)) <= limit && utf8.Valid(b) && json.Unmarshal(b, v) == nil
}

func (c *client) claim(ctx context.Context) (*lease, error) {
	ctx, cancel := context.WithTimeout(ctx, 25*time.Second)
	defer cancel()
	resp, err := c.post(ctx, c.chat+"claim", c.chatToken, struct{}{})
	if err != nil {
		return nil, unavailable
	}
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusNoContent {
		return nil, nil
	}
	var job lease
	if resp.StatusCode != http.StatusOK || !decode(resp.Body, 512, &job) ||
		!uuid.MatchString(job.JobID) || !uuid.MatchString(job.Token) {
		return nil, unavailable
	}
	return &job, nil
}

func (c *client) ack(ctx context.Context, op string, job lease, result outcome) bool {
	ctx, cancel := context.WithTimeout(ctx, rpcTimeout)
	defer cancel()
	resp, err := c.post(ctx, c.chat+op, c.chatToken, struct {
		lease
		outcome
	}{job, result})
	if err != nil {
		return false
	}
	defer resp.Body.Close()
	return resp.StatusCode == http.StatusOK || resp.StatusCode == http.StatusNoContent
}

func (c *client) audio(ctx context.Context, job lease) ([]byte, error) {
	ctx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	resp, err := c.post(ctx, c.files+"audio", c.filesToken, job)
	if err != nil {
		return nil, unavailable
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK || resp.Header.Get("Content-Type") != "audio/mp4" ||
		resp.ContentLength < 12 || resp.ContentLength >= maxAudio || resp.Header.Get("Content-Range") != "" ||
		resp.Header.Get("Content-Encoding") != "" {
		return nil, unavailable
	}
	payload, err := io.ReadAll(io.LimitReader(resp.Body, resp.ContentLength+1))
	if err != nil || int64(len(payload)) != resp.ContentLength {
		return nil, unavailable
	}
	return payload, nil
}

func (c *client) ready(ctx context.Context) bool {
	ctx, cancel := context.WithTimeout(ctx, time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.asr+"/health", nil)
	if err != nil {
		return false
	}
	resp, err := c.http.Do(req)
	if err != nil {
		return false
	}
	defer resp.Body.Close()
	var health struct{ Status string }
	return resp.StatusCode == 200 && decode(resp.Body, 4096, &health) && health.Status == "ok"
}

func (c *client) recognize(ctx context.Context, audio []byte) (outcome, float64) {
	if len(audio) < 12 || len(audio) >= maxAudio || !bytes.Equal(audio[4:8], []byte("ftyp")) {
		return invalid, 0
	}
	var body bytes.Buffer
	writer := multipart.NewWriter(&body)
	// Request the decoded duration for throughput metrics. Ignore segments and words.
	if err := writer.WriteField("response_format", "verbose_json"); err != nil {
		return temporary, 0
	}
	w, err := writer.CreatePart(textproto.MIMEHeader{
		"Content-Type":        {"audio/mp4"},
		"Content-Disposition": {`form-data; name="file"; filename="voice.m4a"`},
	})
	if err != nil {
		return temporary, 0
	}
	if _, err = w.Write(audio); err != nil || writer.Close() != nil {
		return temporary, 0
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.asr+"/v1/audio/transcriptions", &body)
	if err != nil {
		return temporary, 0
	}
	req.Header.Set("Content-Type", writer.FormDataContentType())
	resp, err := c.http.Do(req)
	if err != nil {
		return temporary, 0
	}
	defer resp.Body.Close()
	if resp.StatusCode == 400 || resp.StatusCode == 413 {
		return invalid, 0
	}
	var data struct {
		Text     *string
		Duration float64
	}
	if resp.StatusCode != 200 || !decode(resp.Body, 1<<20, &data) || data.Text == nil {
		return temporary, 0
	}
	// The stored duration was measured before the AAC encoder added frame padding.
	if data.Duration <= 0 || data.Duration > 301 || len(*data.Text) > maxText || strings.ContainsRune(*data.Text, 0) {
		return invalid, 0
	}
	text := strings.TrimSpace(*data.Text)
	return outcome{Text: &text}, data.Duration
}

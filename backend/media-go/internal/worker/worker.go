// Package worker executes a leased job without holding a database transaction.
package worker

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"strconv"
	"time"

	"github.com/google/uuid"
	"simplechat/media/internal/formats"
)

type Worker struct {
	store   *storage
	scanner string
}

func New() (*Worker, error) {
	bucket := os.Getenv("SIMPLECHAT_S3_BUCKET")
	if bucket == "" {
		bucket = "simplechat-media"
	}
	store, err := newStorage(os.Getenv("SIMPLECHAT_S3_ENDPOINT"), bucket, os.Getenv("SIMPLECHAT_S3_ACCESS_KEY"), os.Getenv("SIMPLECHAT_S3_SECRET_KEY"))
	if err != nil {
		return nil, err
	}
	host := os.Getenv("SIMPLECHAT_CLAMAV_HOST")
	if host == "" {
		host = "clamav"
	}
	port := os.Getenv("SIMPLECHAT_CLAMAV_PORT")
	if port == "" {
		port = "3310"
	}
	n, err := strconv.Atoi(port)
	if err != nil || n < 1 || n > 65535 {
		return nil, errors.New("invalid ClamAV port")
	}
	return &Worker{store, net.JoinHostPort(host, port)}, nil
}

// Payloads were checked at intake, but the queue also contains rows written
// by the Python worker. Do not construct keys from arbitrary JSON strings.
type command struct {
	Upload   string `json:"upload_id"`
	Source   string `json:"source_id"`
	Kind     string `json:"kind"`
	MIME     string `json:"mime"`
	Suffix   string `json:"suffix"`
	Size     int64  `json:"size"`
	Preview  bool   `json:"preview"`
	Private  bool   `json:"private"`
	Incoming bool   `json:"incoming"`
}

func validID(s string) bool { id, err := uuid.Parse(s); return err == nil && id.String() == s }

func (w *Worker) Execute(ctx context.Context, asset, kind string, payload json.RawMessage) (string, json.RawMessage, error) {
	var c command
	if err := json.Unmarshal(payload, &c); err != nil || !validID(asset) || !validID(c.Upload) {
		return "", nil, errors.New("invalid Media job")
	}
	if err := w.store.init(ctx); err != nil {
		return "", nil, err
	}
	key := "objects/" + asset + "/"
	event, body, err := w.execute(ctx, key, kind, c)
	if err != nil {
		var rejected formats.Rejected
		if !errors.As(err, &rejected) {
			return "", nil, err
		}
		event = "media.rejected"
		body = map[string]any{"reason": string(rejected)}
	}
	body["upload_id"] = c.Upload
	b, err := json.Marshal(body)
	return event, b, err
}

func (w *Worker) execute(ctx context.Context, key, kind string, c command) (string, map[string]any, error) {
	switch kind {
	case "media.delete":
		if c.Private {
			for _, variant := range []string{"source", "content", "preview"} {
				if err := w.store.remove(ctx, key+variant); err != nil {
					return "", nil, err
				}
			}
		}
		if c.Incoming {
			if err := w.store.remove(ctx, "incoming/"+c.Upload); err != nil {
				return "", nil, err
			}
		}
		return "media.deleted", map[string]any{"private": c.Private, "incoming": c.Incoming}, nil
	case "media.copy":
		if !validID(c.Source) || c.Size <= 0 {
			return "", nil, formats.Rejected("copy_missing")
		}
		source := "objects/" + c.Source + "/"
		if err := w.store.copy(ctx, source+"content", key+"content", c.Size); err != nil {
			return "", nil, err
		}
		if c.Preview {
			if err := w.store.copy(ctx, source+"preview", key+"preview", 0); err != nil {
				return "", nil, err
			}
		}
		return "media.copied", map[string]any{}, nil
	case "media.process":
		body, err := w.process(ctx, key, c)
		return "media.ready", body, err
	default:
		return "", nil, errors.New("unknown Media job")
	}
}

func (w *Worker) process(ctx context.Context, key string, c command) (map[string]any, error) {
	if c.Size <= 0 || c.Size > 100<<20 {
		return nil, formats.Rejected("invalid_size")
	}
	dir, err := os.MkdirTemp("", "media-")
	if err != nil {
		return nil, err
	}
	defer os.RemoveAll(dir)
	path := filepath.Join(dir, "input")
	digest, err := w.store.download(ctx, "incoming/"+c.Upload, path, c.Size)
	if err != nil {
		return nil, err
	}
	if _, err = w.store.put(ctx, key+"source", path, "application/octet-stream"); err != nil {
		return nil, err
	}
	name := "upload" + c.Suffix
	if err = formats.Validate(c.Size, c.Kind, name, c.MIME); err != nil {
		return nil, err
	}
	start := time.Now()
	if err = scan(ctx, w.scanner, path); err != nil {
		return nil, err
	}
	if os.Getenv("SIMPLECHAT_LOAD_MEDIA_TIMINGS") == "1" {
		fmt.Println("media_timing scan", time.Since(start).Nanoseconds())
	}
	result, err := formats.Process(ctx, path, c.Kind, name, c.MIME)
	if err != nil {
		return nil, err
	}
	if os.Getenv("SIMPLECHAT_LOAD_MEDIA_TIMINGS") == "1" {
		fmt.Println("media_timing process", time.Since(start).Nanoseconds())
	}
	size, err := w.store.put(ctx, key+"content", result.Content, result.MIME)
	if err != nil {
		return nil, err
	}
	if result.Preview != "" {
		if _, err = w.store.put(ctx, key+"preview", result.Preview, "image/jpeg"); err != nil {
			return nil, err
		}
	}
	if err = w.store.remove(ctx, key+"source"); err != nil {
		return nil, err
	}
	body := map[string]any{"digest": digest, "content_type": result.MIME, "content_size": size,
		"has_preview": result.Preview != "", "width": result.Width, "height": result.Height, "duration": result.Duration}
	if result.Waveform != nil {
		body["waveform"] = result.Waveform
	}
	return body, nil
}

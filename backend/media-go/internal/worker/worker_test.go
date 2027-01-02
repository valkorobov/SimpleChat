package worker

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/google/uuid"

	"simplechat/media/internal/formats"
)

// A fresh ClamD connection must see the exact bounded input, including a
// final partial packet, followed by a zero-length packet.
func scanner(t *testing.T, data []byte, reply string) string {
	t.Helper()
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { l.Close() })
	done := make(chan struct{})
	go func() {
		defer close(done)
		c, err := l.Accept()
		if err != nil {
			return
		}
		defer c.Close()
		c.SetDeadline(time.Now().Add(5 * time.Second))
		var header [10]byte
		if _, err := io.ReadFull(c, header[:]); err != nil || string(header[:]) != "zINSTREAM\x00" {
			t.Error("wrong scanner header")
			return
		}
		var received bytes.Buffer
		for {
			var n uint32
			if err := binary.Read(c, binary.BigEndian, &n); err != nil || n > 65536 {
				t.Error("invalid length")
				return
			}
			if n == 0 {
				break
			}
			if _, err := io.CopyN(&received, c, int64(n)); err != nil {
				t.Error(err)
				return
			}
		}
		if !bytes.Equal(received.Bytes(), data) {
			t.Error("scanner received different input")
		}
		io.WriteString(c, reply)
	}()
	t.Cleanup(func() { l.Close(); <-done })
	return l.Addr().String()
}

func TestScanOnlyAllowsClean(t *testing.T) {
	data := bytes.Repeat([]byte{27}, 65539)
	file := filepath.Join(t.TempDir(), "input")
	if err := os.WriteFile(file, data, 0600); err != nil {
		t.Fatal(err)
	}
	for _, test := range []struct{ reply, expect string }{
		{"stream: OK\x00", "clean"}, {"stream: test FOUND\x00", "unsafe_content"},
		{"stream: OK", "retry"}, {"stream: OK\x00extra", "retry"}, {"stream: ERROR\x00", "retry"}, {"", "retry"}, {strings.Repeat("x", 4096) + "\x00", "retry"},
	} {
		err := scan(t.Context(), scanner(t, data, test.reply), file)
		var rejection formats.Rejected
		outcome := "retry"
		if err == nil {
			outcome = "clean"
		} else if errors.As(err, &rejection) {
			outcome = string(rejection)
		}
		if outcome != test.expect {
			t.Errorf("%s instead of %s", outcome, test.expect)
		}
	}
}

func TestScannerShutdown(t *testing.T) {
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer l.Close()
	path := filepath.Join(t.TempDir(), "input")
	if err := os.WriteFile(path, []byte("body"), 0600); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	result := make(chan error, 1)
	go func() { result <- scan(ctx, l.Addr().String(), path) }()
	l.(*net.TCPListener).SetDeadline(time.Now().Add(5 * time.Second))
	c, err := l.Accept()
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	cancel()
	select {
	case err := <-result:
		if err == nil {
			t.Fatal("cancelled scan succeeded")
		}
	case <-time.After(time.Second):
		t.Fatal("scanner ignored cancellation")
	}
}

func TestOriginalAndCleanup(t *testing.T) {
	for _, test := range []struct {
		reply, kind string
		extra       int64
	}{
		{"stream: OK\x00", "media.ready", 0}, {"stream: test FOUND\x00", "media.rejected", 0},
		{"stream: ERROR\x00", "retry", 0}, {"", "media.rejected", 1}, {"", "media.rejected", -1},
	} {
		t.Run(test.kind, func(t *testing.T) {
			tmp := t.TempDir()
			t.Setenv("TMPDIR", tmp)
			input := bytes.Repeat([]byte("abcd"), 16500)
			upload, asset := uuid.NewString(), uuid.NewString()
			incoming := "/media/incoming/" + upload
			prefix := "/media/objects/" + asset + "/"
			var mu sync.Mutex
			files := map[string][]byte{incoming: input}
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				mu.Lock()
				defer mu.Unlock()
				key := r.URL.Path
				switch r.Method {
				case "HEAD":
					w.WriteHeader(200)
				case "GET":
					w.Header().Set("Content-Length", fmt.Sprint(len(files[key])))
					w.Write(files[key])
				case "PUT":
					files[key], _ = io.ReadAll(r.Body)
					w.WriteHeader(200)
				case "DELETE":
					delete(files, key)
					w.WriteHeader(204)
				default:
					t.Errorf("unexpected request %s", r.Method)
				}
			}))
			defer srv.Close()
			s, err := newStorage(srv.URL, "media", "fixture", "fixture")
			if err != nil {
				t.Fatal(err)
			}
			w := Worker{s, scanner(t, input, test.reply)}
			raw, _ := json.Marshal(command{Upload: upload, Size: int64(len(input)) + test.extra, Kind: "file", MIME: "text/plain"})
			kind, payload, err := w.Execute(t.Context(), asset, "media.process", raw)
			if err != nil {
				kind = "retry"
			}
			if kind != test.kind {
				t.Fatalf("expected %s, got %s: %v", test.kind, kind, err)
			}
			if entries, err := os.ReadDir(tmp); err != nil || len(entries) != 0 {
				t.Fatal("left temporary files")
			}
			mu.Lock()
			hasContent := bytes.Equal(files[prefix+"content"], input)
			_, source := files[prefix+"source"]
			mu.Unlock()
			if hasContent != (kind == "media.ready") || (kind == "media.ready" && source) {
				t.Fatal("unexpected object visibility")
			}
			var result map[string]any
			if err == nil {
				if json.Unmarshal(payload, &result) != nil || result["upload_id"] != upload {
					t.Fatal("invalid result")
				}
				if kind == "media.ready" && (result["digest"] != fmt.Sprintf("%x", sha256.Sum256(input)) || result["content_type"] != "application/octet-stream") {
					t.Fatal("wrong file metadata")
				}
				if test.extra != 0 && result["reason"] != "size_mismatch" {
					t.Fatal("expected size_mismatch")
				}
			}
			raw, _ = json.Marshal(map[string]any{"upload_id": upload, "private": true, "incoming": false, "_cleanup_after": "internal"})
			kind, payload, err = w.Execute(t.Context(), asset, "media.delete", raw)
			if err != nil || kind != "media.deleted" || bytes.Contains(payload, []byte("cleanup")) {
				t.Fatal("invalid delete acknowledgement")
			}
			mu.Lock()
			defer mu.Unlock()
			if len(files) != 1 || !bytes.Equal(files[incoming], input) {
				t.Fatal("private cleanup removed staging or left objects")
			}
		})
	}
}

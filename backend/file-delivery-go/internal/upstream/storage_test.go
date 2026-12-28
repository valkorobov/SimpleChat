package upstream

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"simplechat/file-delivery/internal/delivery"
)

func testStore(t *testing.T, origin string) *Store {
	t.Helper()
	store, err := NewStore(origin, "simplechat-media", "simplechat-delivery", "test-key")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(store.Close)
	return store
}

func TestStorageFullAndPartial(t *testing.T) {
	origin := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		if req.Method != "GET" || req.URL.Path != "/simplechat-media/"+objectKey ||
			!strings.Contains(req.Header.Get("Authorization"), "Credential=simplechat-delivery/") ||
			req.Header.Get("X-Internal-Token") != "" {
			t.Error("unexpected object request")
		}
		switch req.Header.Get("Range") {
		case "":
			io.WriteString(w, "abcdefghij")
		case "bytes=3-5":
			w.Header().Set("Content-Range", "bytes 3-5/10")
			w.WriteHeader(206)
			io.WriteString(w, "def")
		default:
			t.Error("unexpected byte range")
		}
	}))
	defer origin.Close()
	s := testStore(t, origin.URL)
	for _, tc := range []struct {
		interval *delivery.ByteRange
		body     string
	}{
		{nil, "abcdefghij"}, {&delivery.ByteRange{Start: 3, End: 5, Total: 10}, "def"},
	} {
		stream, err := s.Open(t.Context(), objectKey, tc.interval)
		if err != nil {
			t.Fatal(err)
		}
		body, err := io.ReadAll(stream.Body)
		stream.Body.Close()
		if err != nil || stream.Length != int64(len(tc.body)) || string(body) != tc.body {
			t.Errorf("got %q (%d bytes), %v", body, stream.Length, err)
		}
	}
}

func TestStorageFailsBeforeTransfer(t *testing.T) {
	for _, tc := range []struct {
		status int
		header string
	}{
		{403, ""}, {200, ""}, {206, "bytes 1-3/10"}, {206, "bytes 0-2/11"}, {206, "bytes 0-2/*"}, {206, "bytes 0-2/10"},
	} {
		origin := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
			w.Header().Set("Content-Range", tc.header)
			w.WriteHeader(tc.status)
			if tc.header == "bytes 0-2/10" {
				io.WriteString(w, "xx")
			} else {
				io.WriteString(w, "xxx")
			}
		}))
		s := testStore(t, origin.URL)
		_, err := s.Open(t.Context(), objectKey, &delivery.ByteRange{Start: 0, End: 2, Total: 10})
		origin.Close()
		requireError(t, err, 503, "storage_unavailable")
	}
}

// The storage request must end on both early metadata rejection and a client
// disconnect, even if MinIO has sent headers and then stopped writing.
func TestStorageAbortsBlockedStream(t *testing.T) {
	for _, invalidRange := range []bool{false, true} {
		t.Run(map[bool]string{true: "invalid-range", false: "cancel"}[invalidRange], func(t *testing.T) {
			ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
			defer cancel()
			aborted := make(chan struct{})
			origin := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
				w.Header().Set("Content-Length", "5")
				w.WriteHeader(200)
				w.(http.Flusher).Flush()
				select {
				case <-req.Context().Done():
					close(aborted)
				case <-t.Context().Done():
				case <-time.After(5 * time.Second):
				}
			}))
			defer origin.Close()
			s := testStore(t, origin.URL)
			var interval *delivery.ByteRange
			if invalidRange {
				interval = &delivery.ByteRange{Start: 0, End: 4, Total: 10}
			}
			stream, err := s.Open(ctx, objectKey, interval)
			if invalidRange {
				requireError(t, err, 503, "storage_unavailable")
			} else {
				if err != nil {
					t.Fatal(err)
				}
				defer stream.Body.Close()
				cancel()
				if _, err := io.ReadAll(stream.Body); err == nil {
					t.Error("short body accepted")
				}
			}
			select {
			case <-aborted:
			case <-time.After(2 * time.Second):
				t.Error("storage response still open")
			}
		})
	}
}

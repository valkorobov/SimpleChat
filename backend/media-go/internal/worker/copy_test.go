package worker

import (
	"encoding/json"
	"io"
	"maps"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"testing"

	"github.com/google/uuid"
)

func TestCopyAfterPartialFailure(t *testing.T) {
	for _, tc := range []struct{ name, missing, event, reason string }{
		{"retry", "", "media.copied", ""},
		{"source content disappeared", "content", "media.rejected", "copy_missing"},
		{"source preview disappeared", "preview", "media.rejected", "copy_missing"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			source, asset, upload := uuid.NewString(), uuid.NewString(), uuid.NewString()
			src := "/media/objects/" + source + "/"
			dst := "/media/objects/" + asset + "/"
			const content, preview = "original bytes", "thumbnail"
			original := map[string]string{src + "content": content, src + "preview": preview}
			files := maps.Clone(original)
			var mu sync.Mutex
			failPreview := true
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				mu.Lock()
				defer mu.Unlock()
				key := r.URL.Path
				switch r.Method {
				case http.MethodHead:
					if strings.TrimSuffix(key, "/") == "/media" {
						return
					}
					value, ok := files[key]
					if !ok {
						w.WriteHeader(http.StatusNotFound)
						return
					}
					w.Header().Set("Content-Length", strconv.Itoa(len(value)))
				case http.MethodPut:
					from := "/" + strings.TrimPrefix(r.Header.Get("X-Amz-Copy-Source"), "/")
					value, ok := files[from]
					if !ok || !strings.HasPrefix(key, dst) || from != src+strings.TrimPrefix(key, dst) {
						t.Errorf("unexpected copy %q to %q", from, key)
						w.WriteHeader(http.StatusBadRequest)
						return
					}
					if key == dst+"preview" && failPreview {
						w.WriteHeader(http.StatusConflict)
						io.WriteString(w, "<Error><Code>OperationAborted</Code></Error>")
						return
					}
					files[key] = value
					io.WriteString(w, `<CopyObjectResult><ETag>"object"</ETag></CopyObjectResult>`)
				case http.MethodDelete:
					if !strings.HasPrefix(key, dst) {
						t.Errorf("unexpected cleanup of %q", key)
					}
					delete(files, key)
					w.WriteHeader(http.StatusNoContent)
				default:
					t.Errorf("unexpected request %s %s", r.Method, key)
					w.WriteHeader(http.StatusBadRequest)
				}
			}))
			defer server.Close()
			store, err := newStorage(server.URL, "media", "fixture", "fixture")
			if err != nil {
				t.Fatal(err)
			}
			worker := Worker{store: store}
			raw, _ := json.Marshal(command{Upload: upload, Source: source, Size: int64(len(content)), Preview: true})
			event, body, err := worker.Execute(t.Context(), asset, "media.copy", raw)
			if err == nil || event != "" || len(body) != 0 {
				t.Fatalf("preview failure must leave the job retryable, got %q %s %v", event, body, err)
			}
			assertFiles := func(copied bool, hasPreview bool) {
				t.Helper()
				mu.Lock()
				defer mu.Unlock()
				want := maps.Clone(original)
				if copied {
					want[dst+"content"] = content
				}
				if hasPreview {
					want[dst+"preview"] = preview
				}
				if !maps.Equal(files, want) {
					t.Fatalf("storage after copy or cleanup: got %v, want %v", files, want)
				}
			}
			assertFiles(true, false)
			mu.Lock()
			failPreview = false
			if tc.missing != "" {
				delete(files, src+tc.missing)
				delete(original, src+tc.missing)
			}
			mu.Unlock()

			event, body, err = worker.Execute(t.Context(), asset, "media.copy", raw)
			var result map[string]string
			if err != nil || event != tc.event || json.Unmarshal(body, &result) != nil ||
				result["upload_id"] != upload || result["reason"] != tc.reason {
				t.Fatalf("unexpected retry outcome %q %s %v", event, body, err)
			}
			assertFiles(true, tc.missing == "")

			// Chat requests cleanup separately, including for rejected copies.
			cleanup, _ := json.Marshal(command{Upload: upload, Private: true})
			event, _, err = worker.Execute(t.Context(), asset, "media.delete", cleanup)
			if err != nil || event != "media.deleted" {
				t.Fatalf("cleanup: %q %v", event, err)
			}
			assertFiles(false, false)
		})
	}
}

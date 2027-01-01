package upstream

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"simplechat/file-delivery/internal/delivery"
)

func TestTranscriptionRPC(t *testing.T) {
	const (
		worker  = "worker-token-only-for-resolving-voices"
		resolve = "chat-lease-resolver-only-scope-for-delivery"
	)
	job := delivery.VoiceLease{JobID: actorID, Lease: sessionID}
	for _, tc := range []struct {
		response string
		want     int
	}{
		{fmt.Sprintf(`{"key":%q,"size":4096}`, objectKey), 200},
		{fmt.Sprintf(`{"key":%q,"size":0}`, objectKey), 503},
		{fmt.Sprintf(`{"key":%q,"size":4194304}`, objectKey), 503},
		{fmt.Sprintf(`{"key":%q,"size":8}`, strings.Replace(objectKey, "content", "preview", 1)), 503},
		{`{"key":"incoming/test","size":8}`, 503},
		{fileJSON, 503},
		{`{"code":"not_found"}`, 404},
	} {
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			var got delivery.VoiceLease
			if r.URL.Path != "/internal/transcription/resolve" || r.Method != "POST" ||
				r.Header.Get("X-Internal-Token") != resolve || json.NewDecoder(r.Body).Decode(&got) != nil || job != got {
				t.Error("unexpected resolve RPC")
			}
			if tc.want == 404 {
				w.WriteHeader(404)
			}
			fmt.Fprint(w, tc.response)
		}))
		r := testResolver(t, server.URL)
		for _, bad := range []string{"", chatToken, identityToken, worker} {
			if _, err := r.Transcription(worker, bad); err == nil {
				t.Error("allowed missing or shared credential")
			}
		}
		fn, err := r.Transcription(worker, resolve)
		if err != nil {
			t.Fatal(err)
		}
		file, err := fn(t.Context(), job)
		server.Close()
		switch tc.want {
		case 200:
			if err != nil || file.Key != objectKey || file.Kind != "voice" || file.Size != 4096 || file.Preview || file.MIME != "audio/mp4" {
				t.Fatal("unexpected file descriptor")
			}
		case 404:
			requireError(t, err, 404, "not_found")
		default:
			requireError(t, err, 503, "chat_unavailable")
		}
	}
}

package delivery

import (
	"context"
	"crypto/subtle"
	"encoding/json"
	"io"
	"net/http"
)

type VoiceLease struct {
	JobID string `json:"job_id"`
	Lease string `json:"lease"`
}

type ResolveVoice func(context.Context, VoiceLease) (File, error)

// EnableTranscription is called before the server starts, only after the two
// dedicated credentials have been checked against the other RPC credentials.
func (h *Handler) EnableTranscription(key string, resolve ResolveVoice) {
	h.voiceKey, h.voice = key, resolve
}

func (h *Handler) readVoice(w http.ResponseWriter, r *http.Request) error {
	if r.Method != http.MethodPost {
		w.Header().Set("Allow", "POST")
		return &Error{"method_not_allowed", http.StatusMethodNotAllowed}
	}
	keys := r.Header.Values("X-Internal-Token")
	if len(keys) != 1 || h.voiceKey == "" || subtle.ConstantTimeCompare([]byte(keys[0]), []byte(h.voiceKey)) != 1 {
		return &Error{"forbidden", http.StatusForbidden}
	}
	if r.URL.RawQuery != "" || r.URL.RawPath != "" || len(r.Header.Values("Range")) > 0 ||
		r.Header.Get("Content-Type") != "application/json" {
		return invalidRequest
	}
	var job VoiceLease
	d := json.NewDecoder(http.MaxBytesReader(w, r.Body, 512))
	d.DisallowUnknownFields()
	if d.Decode(&job) != nil || d.Decode(new(any)) != io.EOF {
		return invalidRequest
	}
	for _, s := range []string{job.JobID, job.Lease} {
		if id, err := identifier(s); err != nil || id != s {
			return invalidRequest
		}
	}
	file, err := h.voice(r.Context(), job)
	if err != nil {
		return err
	}
	return h.serveObject(w, r, file)
}

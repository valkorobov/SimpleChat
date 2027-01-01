package delivery

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/url"
	"strings"

	"github.com/google/uuid"
)

type Handler struct {
	origin    string
	resolver  Resolver
	store     Store
	onFailure func(context.Context, string)
	voice     ResolveVoice
	voiceKey  string
}

func New(webOrigin string, resolver Resolver, store Store, onFailure func(context.Context, string)) *Handler {
	if onFailure == nil {
		onFailure = func(context.Context, string) {}
	}
	return &Handler{origin: webOrigin, resolver: resolver, store: store, onFailure: onFailure}
}

func (h *Handler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	target, id := matchRoute(r)
	var err error
	switch {
	case h.voice != nil && r.URL.Path == "/internal/transcription/audio":
		r.Pattern = "/internal/transcription/audio"
		err = h.readVoice(w, r)
	case r.Pattern == "":
		writeJSON(w, http.StatusNotFound, `{"detail":"Not Found"}`)
	case r.Method != http.MethodGet:
		w.Header().Set("Allow", "GET")
		writeJSON(w, http.StatusMethodNotAllowed, `{"detail":"Method Not Allowed"}`)
	case r.Pattern == "/health":
		writeJSON(w, http.StatusOK, `{"service":"file-delivery"}`)
	default:
		err = h.read(w, r, target, id)
	}
	if err != nil {
		var public *Error
		if !errors.As(err, &public) {
			public = &Error{"service_unavailable", http.StatusServiceUnavailable}
		}
		body, _ := json.Marshal(public)
		writeJSON(w, public.Status, string(body))
	}
}

func writeJSON(w http.ResponseWriter, status int, body string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	io.WriteString(w, body)
}

// Match decoded paths without the path-cleaning redirects of http.ServeMux.
// Only route templates, never identifiers or query strings, enter telemetry.
func matchRoute(r *http.Request) (target, id string) {
	r.Pattern = ""
	if r.URL.Path == "/health" {
		r.Pattern = "/health"
		return "", ""
	}
	parts := strings.SplitN(r.URL.Path, "/", 6)
	if len(parts) != 5 || parts[0] != "" || parts[1] != "v1" || parts[3] == "" {
		return "", ""
	}
	switch {
	case parts[2] == "messages" && parts[4] == "attachment":
		r.Pattern = "/v1/messages/{message_id}/attachment"
		return "message", parts[3]
	case parts[2] == "chats" && parts[4] == "avatar":
		r.Pattern = "/v1/chats/{chat_id}/avatar"
		return "chat", parts[3]
	case parts[2] == "profiles" && parts[4] == "avatar":
		r.Pattern = "/v1/profiles/{account_id}/avatar"
		return "account", parts[3]
	default:
		return "", ""
	}
}

var invalidRequest = &Error{"invalid_request", http.StatusUnprocessableEntity}

func identifier(value string) (string, error) {
	// uuid.Parse alone ignores the delimiters of the braced form.
	if err := uuid.Validate(value); err != nil {
		return "", invalidRequest
	}
	id, err := uuid.Parse(value)
	if err != nil {
		return "", invalidRequest
	}
	return id.String(), nil
}

// FastAPI selects the last query value for a scalar parameter.
func param(q url.Values, name, fallback string) string {
	if values := q[name]; len(values) > 0 {
		return values[len(values)-1]
	}
	return fallback
}

func (h *Handler) read(w http.ResponseWriter, r *http.Request, target, id string) error {
	attachment := target == "message"
	query, err := url.ParseQuery(r.URL.RawQuery)
	if err != nil {
		return invalidRequest
	}
	session, err := sessionRequest(r, query, attachment, h.origin)
	if err != nil {
		return err
	}
	// As in FastAPI, session resolution precedes validation of the object ID.
	actor, err := h.resolver.ResolveSession(r.Context(), session)
	if err != nil {
		return err
	}
	canonical, err := identifier(id)
	if err != nil {
		return err
	}
	req := FileRequest{Actor: actor, Target: target, Identifier: canonical}
	if attachment {
		switch param(query, "variant", "content") {
		case "preview":
			req.Preview = true
		case "content":
		default:
			return invalidRequest
		}
	}
	file, err := h.resolver.ResolveFile(r.Context(), req)
	if err != nil {
		return err
	}
	return h.serveObject(w, r, file)
}

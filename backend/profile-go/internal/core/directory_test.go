package core

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"testing"

	"github.com/google/uuid"
)

func TestLookupChecksOwnerVersionAndIdentityErrors(t *testing.T) {
	id := uuid.MustParse(actorID)
	record := Entry{id, "name", "🧑", 1}
	for _, tc := range []struct {
		label  string
		status int
		data   any
		want   error
	}{
		{"current", 200, record, nil},
		{"wrong-owner", 200, Entry{uuid.New(), "name", "X", 3}, unavailable},
		{"bad-name", 200, Entry{id, "Name", "X", 1}, unavailable},
		{"bad-version", 200, Entry{id, "name", "X", 0}, unavailable},
		{"empty-display", 200, Entry{id, "name", "", 1}, unavailable},
		{"invalid-display", 200, Entry{id, "name", strings.Repeat("🧑", 81), 1}, unavailable},
		{"unexpected-field", 200, map[string]any{"account_id": id, "username": "name", "display_name": "X", "profile_version": 1, "private": true}, unavailable},
		{"not-found", 404, map[string]string{"code": "profile_not_found"}, ErrNotFound},
		{"unexpected-404", 404, map[string]string{"code": "internal_error"}, unavailable},
		{"refused", 403, map[string]string{"code": "forbidden"}, unavailable},
		{"offline", 503, nil, unavailable},
	} {
		t.Run(tc.label, func(t *testing.T) {
			s := service(t, "session", func(w http.ResponseWriter, r *http.Request) { write(w, tc.status, tc.data) }, nil)
			got, err := s.Lookup(t.Context(), id)
			if !errors.Is(err, tc.want) || tc.want == nil && got != record || tc.want != nil && got != (Entry{}) {
				t.Fatalf("unexpected result %+v, %v", got, err)
			}
		})
	}
}

func TestNameReassignmentRequiresFreshLookup(t *testing.T) {
	first := Entry{uuid.New(), "name", "First", 1}
	next := Entry{uuid.New(), "name", "Next", 1}
	responses := make(chan Entry, 3)
	responses <- first
	responses <- next
	responses <- Entry{first.AccountID, "renamed", "First", 2}
	close(responses)
	s := service(t, "session", func(w http.ResponseWriter, r *http.Request) { write(w, 200, <-responses) }, nil)
	for _, want := range []Entry{first, next} {
		got, err := s.lookup(t.Context(), "username", "name")
		if err != nil || got != want {
			t.Fatalf("wrong owner %+v, %v", got, err)
		}
	}
	if _, err := s.lookup(t.Context(), "username", "name"); !errors.Is(err, unavailable) {
		t.Fatal("returned a different username")
	}
}

func TestExportPageAllowsFullUnicodeAndChecksCursor(t *testing.T) {
	rows := make([]Entry, PageSize)
	for i := range rows {
		rows[i] = Entry{uuid.UUID{0: byte(i + 1)}, fmt.Sprintf("user%d", i), strings.Repeat("🚀", 80), 1}
	}
	s := service(t, "session", func(w http.ResponseWriter, r *http.Request) {
		var req map[string]*uuid.UUID
		if r.URL.Path != "/internal/profiles/export" || json.NewDecoder(r.Body).Decode(&req) != nil || len(req) != 1 {
			t.Error("unexpected export request")
		}
		id, ok := req["after"]
		if !ok {
			t.Error("missing cursor")
		}
		if id == nil {
			b, _ := json.Marshal(rows)
			// Even an encoder using surrogate pairs for every code point fits.
			_, _ = w.Write([]byte(strings.ReplaceAll(string(b), "🚀", `\ud83d\ude80`)))
		} else {
			if *id != rows[PageSize-1].AccountID {
				t.Error("wrong cursor")
			}
			write(w, 200, []Entry{})
		}
	}, nil)
	got, err := s.Page(t.Context(), nil)
	if err != nil || len(got) != PageSize || got[0] != rows[0] || got[PageSize-1] != rows[PageSize-1] {
		t.Fatalf("wrong first page %d entries, %v", len(got), err)
	}
	end, err := s.Page(t.Context(), &got[PageSize-1].AccountID)
	if err != nil || len(end) != 0 {
		t.Fatal("failed to read terminal empty page")
	}
}

func TestInvalidPageCannotCompleteReconciliation(t *testing.T) {
	a := Entry{uuid.UUID{1}, "aaaa", "A", 1}
	b := Entry{uuid.UUID{2}, "bbbb", "B", 2}
	for _, tc := range []struct {
		rows  []Entry
		after *uuid.UUID
	}{
		{nil, nil},
		{[]Entry{b, a}, nil},
		{[]Entry{b, b}, nil},
		{[]Entry{a}, &a.AccountID},
		{[]Entry{a}, &b.AccountID},
		{[]Entry{a, {}}, nil},
		{make([]Entry, PageSize+1), nil},
	} {
		s := service(t, "identity", func(w http.ResponseWriter, r *http.Request) { write(w, 200, tc.rows) }, nil)
		if rows, err := s.Page(t.Context(), tc.after); err == nil || rows != nil {
			t.Fatal("inconsistent export accepted")
		}
	}
}

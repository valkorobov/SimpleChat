package core

import (
	"bytes"
	"context"
	"encoding/json/v2"
	"errors"
	"regexp"
	"unicode/utf8"

	"github.com/google/uuid"

	"simplechat/chat-read/shared"
)

const PageSize = 250

var (
	ErrNotFound = errors.New("profile_not_found")
	unavailable = errors.New("service_unavailable")
	username    = regexp.MustCompile(`^[a-z0-9_]{4,32}$`)
)

type Entry struct {
	AccountID   uuid.UUID `json:"account_id"`
	Username    string    `json:"username"`
	DisplayName string    `json:"display_name"`
	Version     int64     `json:"profile_version"`
}

func (e Entry) Valid() bool {
	return e.AccountID != uuid.Nil && username.MatchString(e.Username) && e.Version > 0 &&
		e.DisplayName != "" && utf8.ValidString(e.DisplayName) && utf8.RuneCountInString(e.DisplayName) <= 80
}

func (s *Service) Lookup(ctx context.Context, id uuid.UUID) (Entry, error) {
	return s.lookup(ctx, "account_id", id.String())
}

func (s *Service) lookup(ctx context.Context, field, key string) (Entry, error) {
	body, err := s.RPC.ProfileLookup(ctx, s.key, map[string]string{field: key})
	if err != nil {
		var e *shared.Error
		if errors.As(err, &e) && e.Status == 404 && e.Code == "profile_not_found" {
			return Entry{}, ErrNotFound
		}
		return Entry{}, unavailable
	}
	var row Entry
	if err = json.Unmarshal(body, &row, json.RejectUnknownMembers(true)); err != nil || !row.Valid() ||
		(field == "account_id" && row.AccountID.String() != key) || (field == "username" && row.Username != key) {
		s.Monitor.Failure(ctx, "http.identity")
		return Entry{}, unavailable
	}
	return row, nil
}

// Page accepts only strictly increasing UUIDs, including across page boundaries.
// A malformed response must never be treated as the end of reconciliation.
func (s *Service) Page(ctx context.Context, after *uuid.UUID) ([]Entry, error) {
	body, err := s.RPC.ProfileExport(ctx, s.key, after)
	if err != nil {
		return nil, unavailable
	}
	var rows []Entry
	if err = json.Unmarshal(body, &rows, json.RejectUnknownMembers(true)); err != nil || rows == nil || len(rows) > PageSize {
		return nil, unavailable
	}
	for i := range rows {
		row := &rows[i]
		if !row.Valid() || after != nil && bytes.Compare(row.AccountID[:], after[:]) <= 0 {
			return nil, unavailable
		}
		after = &row.AccountID
	}
	return rows, nil
}

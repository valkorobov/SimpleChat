// Package query reads the existing Chat schema. A single read-only snapshot
// covers both access checks and the data returned for each request.
package query

import "time"

type Record = map[string]any

type Version struct {
	ChatID       string
	LastEventSeq int64
	LastReadSeq  int64
}

type peer struct {
	AccountID   string `json:"account_id"`
	Username    string `json:"username"`
	DisplayName string `json:"display_name"`
}

type Error struct {
	Status int
	Code   string
}

func (e *Error) Error() string { return e.Code }

func Fail(status int, code string) error { return &Error{status, code} }

// Time preserves the microsecond representation of the Python HTTP contract.
func Time(t time.Time) string {
	if t.Nanosecond() == 0 {
		return t.UTC().Format(time.RFC3339)
	}
	return t.UTC().Format("2006-01-02T15:04:05.000000Z")
}

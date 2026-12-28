// Package delivery serves authorized attachments and avatars from private storage.
package delivery

import (
	"context"
	"io"
)

// Error is a public SimpleChat error. Keep transport details out of Code.
type Error struct {
	Code   string `json:"code"`
	Status int    `json:"-"`
}

func (e *Error) Error() string { return e.Code }

type SessionRequest struct {
	AccessToken string  `json:"access_token"`
	Client      string  `json:"client"`
	ExpectedID  string  `json:"expected_id"`
	Activity    bool    `json:"activity"`
	IP          *string `json:"ip"`
}

type FileRequest struct {
	Actor      string `json:"actor"`
	Target     string `json:"target"`
	Identifier string `json:"identifier"`
	Preview    bool   `json:"preview"`
}

type File struct {
	Key     string `json:"key"`
	Name    string `json:"name"`
	MIME    string `json:"mime"`
	Kind    string `json:"kind"`
	Size    int64  `json:"size"`
	Preview bool   `json:"preview"`
}

type Resolver interface {
	ResolveSession(context.Context, SessionRequest) (string, error)
	ResolveFile(context.Context, FileRequest) (File, error)
}

// ByteRange carries inclusive offsets and the expected object size from Chat.
// Nil means the entire object.
type ByteRange struct {
	Start, End, Total int64
}

type Stream struct {
	Body   io.ReadCloser
	Length int64
}

type Store interface {
	Open(context.Context, string, *ByteRange) (Stream, error)
}

package delivery

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"
	"time"
)

type objectBody struct {
	io.Reader
	read, closed int
}

func (b *objectBody) Read(buf []byte) (int, error) {
	n, err := b.Reader.Read(buf)
	b.read += n
	return n, err
}

func (b *objectBody) Close() error {
	b.closed++
	return nil
}

func video(data string) (*services, *objectBody) {
	body := &objectBody{Reader: strings.NewReader(data)}
	file := File{Key: "objects/example/content", Name: "clip.mp4", MIME: "video/mp4", Kind: "video", Size: 10}
	return &services{file: file, body: body, length: int64(len(data))}, body
}

func TestVideoRanges(t *testing.T) {
	for _, test := range []struct {
		header, data string
		start, end   int64
	}{
		{"bytes=0-0", "0", 0, 0},
		{"bytes=3-5", "345", 3, 5},
		{"bytes=0003-05", "345", 3, 5},
		{"bytes=7-", "789", 7, 9},
		{"bytes=-4", "6789", 6, 9},
		{"bytes=4-999999999999999999", "456789", 4, 9},
		{"bytes=-20", "0123456789", 0, 9},
	} {
		t.Run(test.header, func(t *testing.T) {
			s, body := video(test.data)
			r := request(playback, "playback")
			r.Header.Set("Range", test.header)
			w := s.get(t, r, 206, test.data)
			want := "bytes " + strconv.FormatInt(test.start, 10) + "-" + strconv.FormatInt(test.end, 10) + "/10"
			if w.Header().Get("Content-Range") != want || w.Header().Get("Content-Length") != strconv.Itoa(len(test.data)) ||
				w.Header().Get("Accept-Ranges") != "bytes" || w.Header().Get("Content-Type") != "video/mp4" ||
				w.Header().Get("Cross-Origin-Resource-Policy") != "same-origin" {
				t.Fatalf("unexpected headers %v", w.Header())
			}
			if len(s.opened) != 1 || s.opened[0] != s.file.Key || s.interval == nil ||
				*s.interval != (ByteRange{Start: test.start, End: test.end, Total: 10}) || body.closed != 1 {
				t.Fatal("wrong S3 read")
			}
		})
	}
}

func TestInvalidRangeNeverOpensS3(t *testing.T) {
	for _, value := range []string{"", "Bytes=0-3", "bytes=1-2,3-4", "bytes=-", "bytes=-0", "bytes=10-", "bytes=7-2", "bytes=0-0000000000000000001", "bytes=+1-", "bytes=1- ", "foo=0-2"} {
		s, _ := video("")
		r := request(attachment, "ios")
		r.Header.Set("Range", value)
		w := s.get(t, r, 416, "")
		if w.Header().Get("Content-Range") != "bytes */10" || len(s.files) != 1 || len(s.opened) != 0 {
			t.Fatalf("wrong error for %q", value)
		}
	}
}

func TestFullVideo(t *testing.T) {
	s, body := video("0123456789")
	w := s.get(t, request(attachment, "ios"), 200, "0123456789")
	if s.interval != nil || w.Header().Get("Content-Range") != "" || w.Header().Get("Accept-Ranges") != "bytes" ||
		w.Header().Get("Content-Length") != "10" || body.closed != 1 {
		t.Fatalf("invalid full video %v", w.Header())
	}
}

func TestNonVideoResponsesIgnoreRanges(t *testing.T) {
	for _, test := range []struct {
		kind, path, mime, contentType, disposition string
	}{
		{"file", attachment, "text/html", "application/octet-stream", "attachment; filename*=UTF-8''%D1%8F%20%2F%2B%0D%0A.html"},
		{"voice", attachment, "audio/mp4", "audio/mp4", `attachment; filename="voice.m4a"`},
		{"photo", attachment, "image/jpeg", "image/jpeg", ""},
		{"avatar", chatAvatar, "image/jpeg", "image/jpeg", ""},
		{"video", attachment + "?variant=preview", "image/jpeg", "image/jpeg", ""},
	} {
		t.Run(test.kind, func(t *testing.T) {
			s, body := video("123")
			s.file.Kind = test.kind
			s.file.MIME = test.mime
			s.file.Name = "я /+\r\n.html"
			if test.kind == "video" {
				s.file.Preview = true
			} else {
				s.file.Size = 3
			}
			r := request(test.path, "ios")
			r.Header.Set("Range", "bytes=0-0")
			w := s.get(t, r, 200, "123")
			headers := w.Header()
			if headers.Get("Accept-Ranges") != "" || headers.Get("Content-Range") != "" ||
				headers.Get("Content-Length") != "3" || headers.Get("Content-Type") != test.contentType ||
				headers.Get("Content-Disposition") != test.disposition ||
				(headers.Get("Content-Security-Policy") == "default-src 'none'; sandbox") != (test.kind == "file") {
				t.Fatalf("wrong headers: %v", headers)
			}
			if s.interval != nil || body.closed != 1 {
				t.Fatal("wrong S3 read")
			}
		})
	}
}

func TestBadMetadataBeforeCommit(t *testing.T) {
	for _, test := range []struct {
		preview bool
		value   string
		length  int64
	}{
		{false, "", 9}, {false, "", 11}, {false, "bytes=2-4", 4}, {true, "", 0}, {true, "", 5<<20 + 1},
	} {
		s, body := video("never read")
		s.file.Preview = test.preview
		s.length = test.length
		path := attachment
		if test.preview {
			path += "?variant=preview"
		}
		r := request(path, "ios")
		if test.value != "" {
			r.Header.Set("Range", test.value)
		}
		w := s.get(t, r, 503, `{"code":"storage_unavailable"}`)
		if w.Header().Get("Content-Type") != "application/json" || body.read != 0 || body.closed != 1 ||
			len(s.failures) != 1 || s.failures[0] != "file.open" {
			t.Fatal("invalid length handling")
		}
	}
}

func TestMinIOFailure(t *testing.T) {
	s, _ := video("")
	s.openErr = errors.New("private object path")
	s.get(t, request(attachment, "ios"), 503, `{"code":"storage_unavailable"}`)
	if len(s.failures) != 1 || s.failures[0] != "file.open" {
		t.Fatal("not reported")
	}
}

func expectAbort(t *testing.T, run func()) {
	t.Helper()
	defer func() {
		if got := recover(); got != http.ErrAbortHandler {
			t.Fatalf("expected http.ErrAbortHandler, got %v", got)
		}
	}()
	run()
}

func TestShortReadAbortsAfterCommit(t *testing.T) {
	s, body := video("123")
	s.length = 10
	w := httptest.NewRecorder()
	expectAbort(t, func() { s.serve(w, request(attachment, "ios")) })
	if w.Code != 200 || w.Body.String() != "123" || body.closed != 1 ||
		len(s.failures) != 1 || s.failures[0] != "file.stream" {
		t.Fatal("short read did not abort cleanly")
	}
}

type disconnected struct{ *httptest.ResponseRecorder }

func (w disconnected) Write([]byte) (int, error) {
	return 0, io.ErrClosedPipe
}

func TestDisconnectedClientStopsReading(t *testing.T) {
	s, body := video(strings.Repeat("x", 1<<20))
	s.file.Size = s.length
	expectAbort(t, func() { s.serve(disconnected{httptest.NewRecorder()}, request(attachment, "ios")) })
	if body.read == 0 || body.read > 128<<10 || body.closed != 1 {
		t.Fatalf("read %d after disconnect", body.read)
	}
}

type pipeResponse struct {
	*httptest.ResponseRecorder
	writer io.Writer
}

func (w pipeResponse) Write(p []byte) (int, error) { return w.writer.Write(p) }

// A stalled client must apply backpressure to the object reader. Close the
// client pipe mid-transfer, then reuse the handler for the next download.
func TestSlowClientAndRepeatedCancellation(t *testing.T) {
	const size = 1 << 20
	s, _ := video("")
	s.length, s.file.Size = size, size
	server := New(origin, s, s, nil)
	data := strings.Repeat("x", size)
	for range 8 {
		body := &objectBody{Reader: strings.NewReader(data)}
		s.body = body
		reader, writer := io.Pipe()
		out := pipeResponse{httptest.NewRecorder(), writer}
		done := make(chan any, 1)
		go func() {
			defer writer.Close()
			defer func() { done <- recover() }()
			server.ServeHTTP(out, request(attachment, "ios"))
		}()
		var first [1]byte
		_, err := io.ReadFull(reader, first[:])
		reader.Close()
		if err != nil || first[0] != 'x' {
			t.Fatal("no initial data")
		}
		select {
		case result := <-done:
			if result != http.ErrAbortHandler || body.closed != 1 || body.read > 128<<10 {
				t.Fatal("abandoned transfer leaked or read ahead")
			}
		case <-time.After(2 * time.Second):
			t.Fatal("transfer blocked after cancellation")
		}
	}
	s.body = io.NopCloser(strings.NewReader(data))
	out := httptest.NewRecorder()
	server.ServeHTTP(out, request(attachment, "ios"))
	if out.Code != 200 || out.Body.String() != data {
		t.Fatal("download after cancellation failed")
	}
}

func TestCanceledBeforeFirstBlock(t *testing.T) {
	s, body := video("0123456789")
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	expectAbort(t, func() { s.serve(httptest.NewRecorder(), request(attachment, "ios").WithContext(ctx)) })
	if body.closed != 1 || body.read != 0 {
		t.Fatal("leaked or read canceled stream")
	}
}

package delivery

import (
	"fmt"
	"io"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
)

// Single range only. With at most 18 decimal digits, both endpoints fit int64.
var singleRange = regexp.MustCompile(`^bytes=([0-9]{0,18})-([0-9]{0,18})$`)

func byteRange(header string, size int64) *ByteRange {
	match := singleRange.FindStringSubmatch(header)
	if match == nil || size <= 0 {
		return nil
	}
	start, _ := strconv.ParseInt(match[1], 10, 64)
	end, _ := strconv.ParseInt(match[2], 10, 64)
	if match[1] == "" {
		if end == 0 {
			return nil
		}
		return &ByteRange{Start: max(0, size-end), End: size - 1, Total: size}
	}
	if match[2] == "" || end >= size {
		end = size - 1
	}
	if start > end {
		return nil
	}
	return &ByteRange{Start: start, End: end, Total: size}
}

var unavailable = &Error{"storage_unavailable", http.StatusServiceUnavailable}

func (h *Handler) serveObject(w http.ResponseWriter, r *http.Request, file File) error {
	if h.store == nil {
		return unavailable
	}
	video := file.Kind == "video" && !file.Preview
	var interval *ByteRange
	if headers := r.Header.Values("Range"); video && len(headers) != 0 {
		interval = byteRange(headers[0], file.Size)
		if interval == nil {
			w.Header().Set("Content-Range", fmt.Sprintf("bytes */%d", file.Size))
			w.Header().Set("Content-Length", "0")
			w.WriteHeader(http.StatusRequestedRangeNotSatisfiable)
			return nil
		}
	}

	ctx := r.Context()
	stream, err := h.store.Open(ctx, file.Key, interval)
	if err != nil {
		h.onFailure(ctx, "file.open")
		return unavailable
	}
	defer stream.Body.Close()
	expected := file.Size
	if interval != nil {
		expected = interval.End - interval.Start + 1
	}
	// Chat describes the original asset. A preview has its own length.
	if stream.Length <= 0 || (file.Preview && stream.Length > 5<<20) ||
		(!file.Preview && stream.Length != expected) {
		h.onFailure(ctx, "file.open")
		return unavailable
	}
	if ctx.Err() != nil {
		panic(http.ErrAbortHandler)
	}

	headers := w.Header()
	headers.Set("Content-Type", file.MIME)
	headers.Set("Content-Length", strconv.FormatInt(stream.Length, 10))
	headers.Set("Cross-Origin-Resource-Policy", "same-origin")
	switch file.Kind {
	case "file":
		// Even an older record with a browser-renderable type is download-only.
		name := strings.ReplaceAll(url.QueryEscape(file.Name), "+", "%20")
		headers.Set("Content-Type", "application/octet-stream")
		headers.Set("Content-Disposition", "attachment; filename*=UTF-8''"+name)
		headers.Set("Content-Security-Policy", "default-src 'none'; sandbox")
	case "voice":
		headers.Set("Content-Disposition", `attachment; filename="voice.m4a"`)
	}
	if video {
		headers.Set("Accept-Ranges", "bytes")
	}
	if interval != nil {
		headers.Set("Content-Range", fmt.Sprintf("bytes %d-%d/%d", interval.Start, interval.End, interval.Total))
		w.WriteHeader(http.StatusPartialContent)
	} else {
		w.WriteHeader(http.StatusOK)
	}
	// CopyN bounds the transfer and turns early EOF into an error. Once headers
	// are committed, abort instead of appending an error document to the file.
	if _, err := io.CopyN(w, stream.Body, stream.Length); err != nil {
		h.onFailure(ctx, "file.stream")
		panic(http.ErrAbortHandler)
	}
	return nil
}

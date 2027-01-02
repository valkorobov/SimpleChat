// Package formats processes local files after the worker's antivirus check.
// Input and outputs reside in a per-job temporary directory owned by the caller.
package formats

import (
	"bytes"
	"context"
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"time"
)

const mib = 1 << 20

// Rejected names a permanent failure safe to send to Chat.
type Rejected string

func (r Rejected) Error() string { return string(r) }

type Result struct {
	Content, Preview, MIME string
	Width, Height          *int
	Duration               *float64
	Waveform               []int
}

var limits = map[string]int64{
	"avatar": 5 * mib, "photo": 20 * mib, "video": 100 * mib, "voice": 10 * mib, "file": 100 * mib,
}

var inline = map[string]string{
	".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".png": "image/png",
	".heic": "image/heic", ".heif": "image/heif", ".mp4": "video/mp4", ".mov": "video/quicktime",
}

// Validate runs before scanning. Voice format checks happen after scanning.
func Validate(size int64, kind, name, mime string) error {
	if size <= 0 || size > limits[kind] {
		return Rejected("invalid_size")
	}
	if kind == "file" || kind == "voice" {
		return nil
	}
	expected := inline[strings.ToLower(filepath.Ext(name))]
	base, _, _ := strings.Cut(mime, ";")
	base = strings.ToLower(strings.TrimSpace(base))
	if expected == "" || (base != expected && base != "application/octet-stream") ||
		(kind == "video") != strings.HasPrefix(expected, "video/") {
		return Rejected("unsupported_type")
	}
	return nil
}

// Process must only be called on immutable, successfully scanned bytes.
func Process(ctx context.Context, path, kind, name, mime string) (Result, error) {
	if err := ctx.Err(); err != nil {
		return Result{}, err
	}
	path, err := filepath.Abs(path)
	if err != nil {
		return Result{}, err
	}
	f, err := os.Open(path)
	if err != nil {
		return Result{}, err
	}
	defer f.Close()
	stat, err := f.Stat()
	if err != nil {
		return Result{}, err
	}
	if err = Validate(stat.Size(), kind, name, mime); err != nil {
		return Result{}, err
	}
	if kind == "file" {
		if err := checkArchive(f, stat.Size()); err != nil {
			return Result{}, err
		}
		return Result{Content: path, MIME: "application/octet-stream"}, nil
	}
	var header [12]byte
	n, err := io.ReadFull(f, header[:])
	if err != nil && !errors.Is(err, io.ErrUnexpectedEOF) {
		return Result{}, err
	}
	switch kind {
	case "photo", "avatar":
		return image(ctx, path, kind, strings.ToLower(filepath.Ext(name)), f, header[:n])
	case "voice":
		if mime != "audio/webm" && mime != "audio/mp4" {
			return Result{}, Rejected("unsupported_type")
		}
		if mime == "audio/webm" {
			if !bytes.HasPrefix(header[:n], []byte("\x1aE\xdf\xa3")) {
				return Result{}, Rejected("invalid_media")
			}
			return voice(ctx, path, "matroska", "opus")
		}
	}
	if n < 8 || string(header[4:8]) != "ftyp" {
		return Result{}, Rejected("invalid_media")
	}
	if kind == "voice" {
		return voice(ctx, path, "mov", "aac")
	}
	return video(ctx, path)
}

// Limit decoder output independently of file, CPU and address-space limits.
type outputBuffer struct {
	buf   bytes.Buffer
	limit int
}

func (b *outputBuffer) Write(p []byte) (int, error) {
	if len(p) > b.limit-b.buf.Len() {
		return 0, Rejected("invalid_media")
	}
	return b.buf.Write(p)
}

func run(ctx context.Context, dir string, seconds int, stdin io.Reader, limit int, binary string, args ...string) ([]byte, error) {
	path, err := exec.LookPath(binary)
	if err != nil {
		return nil, err
	}
	child, cancel := context.WithTimeout(ctx, time.Duration(seconds)*time.Second)
	defer cancel()
	if runtime.GOOS == "linux" {
		args = append([]string{"--as=2147483648", "--fsize=105906176", "--cpu=" + strconv.Itoa(seconds), "--", path}, args...)
		path = "prlimit"
	}
	cmd := exec.CommandContext(child, path, args...)
	cmd.Dir = dir
	cmd.Env = []string{"PATH=" + os.Getenv("PATH"), "LC_ALL=C", "TMPDIR=" + dir}
	cmd.Stdin = stdin
	out := outputBuffer{limit: limit}
	cmd.Stdout = &out
	err = cmd.Run()
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	if err != nil {
		var exit *exec.ExitError
		if errors.As(err, &exit) {
			if binary == "media-image" && exit.ExitCode() == 2 {
				return nil, Rejected("invalid_size")
			}
			if exit.ExitCode() == 126 || exit.ExitCode() == 127 {
				return nil, err
			}
			return nil, Rejected("invalid_media")
		}
		return nil, err
	}
	return out.buf.Bytes(), nil
}

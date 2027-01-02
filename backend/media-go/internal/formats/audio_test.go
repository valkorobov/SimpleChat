package formats

import (
	"bytes"
	"context"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"testing"
	"time"
)

// The backend CI job installs the encoders. The Go-only cross-build
// container has no native media packages.
func encodeSample(t *testing.T, path string, args ...string) {
	t.Helper()
	for _, tool := range []string{"ffmpeg", "ffprobe"} {
		if _, err := exec.LookPath(tool); err != nil {
			t.Skip("requires FFmpeg and ffprobe")
		}
	}
	ctx, cancel := context.WithTimeout(t.Context(), 30*time.Second)
	defer cancel()
	options := append([]string{"-nostdin", "-v", "error"}, args...)
	cmd := exec.CommandContext(ctx, "ffmpeg", append(options, path)...)
	if output, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("generate input: %v: %s", err, output)
	}
}

func silence(t *testing.T, duration float64, ext string, tracks int) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "input."+ext)
	args := []string{"-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono", "-t", strconv.FormatFloat(duration, 'f', -1, 64)}
	for range tracks {
		args = append(args, "-map", "0:a")
	}
	codec := "libopus"
	if ext == "m4a" {
		codec = "aac"
	}
	encodeSample(t, path, append(args, "-metadata", "title=private-recording-title", "-c:a", codec)...)
	return path
}

func TestVoiceLimitsAndMetadata(t *testing.T) {
	for _, seconds := range []float64{0.98, 1, 300, 300.1} {
		path := silence(t, seconds, "webm", 1)
		out, err := Process(t.Context(), path, "voice", "note.webm", "audio/webm")
		if seconds < 1 || seconds > 300 {
			if err != Rejected("invalid_duration") {
				t.Fatalf("accepted or truncated %g s: %v", seconds, err)
			}
			continue
		}
		if err != nil || out.Duration == nil || *out.Duration != seconds || out.Preview != "" || out.MIME != "audio/mp4" || len(out.Waveform) != 48 {
			t.Fatalf("unexpected result for %g s: %+v %v", seconds, out, err)
		}
		for _, level := range out.Waveform {
			if level != 0 {
				t.Fatal("silence is not flat")
			}
		}
		if data, err := os.ReadFile(out.Content); err != nil || bytes.Contains(data, []byte("private-recording-title")) {
			t.Fatal("missing or unstripped audio")
		}
	}
}

func TestAACAndIncompatibleContainers(t *testing.T) {
	path := silence(t, 1.5, "m4a", 1)
	out, err := Process(t.Context(), path, "voice", "note.m4a", "audio/mp4")
	if err != nil || out.Duration == nil || math.Abs(*out.Duration-1.5) > 0.05 {
		t.Fatalf("unexpected duration: %+v %v", out, err)
	}
	if data, err := os.ReadFile(out.Content); err != nil || bytes.Contains(data, []byte("private-recording-title")) {
		t.Fatal("missing or unstripped audio")
	}
	if _, err := Process(t.Context(), path, "voice", "note.webm", "audio/webm"); err != Rejected("invalid_media") {
		t.Fatal("accepted disguised MP4", err)
	}
	if err := os.Truncate(path, 24); err != nil {
		t.Fatal(err)
	}
	if _, err := Process(t.Context(), path, "voice", "note.m4a", "audio/mp4"); err != Rejected("invalid_media") {
		t.Fatal("expected invalid_media for truncated MP4", err)
	}
	if _, err := Process(t.Context(), silence(t, 2, "m4a", 2), "voice", "note.m4a", "audio/mp4"); err != Rejected("unsupported_type") {
		t.Fatal("accepted duplicate track", err)
	}
}

func TestHEVCMovieToAVCWithAudioAndPoster(t *testing.T) {
	path := filepath.Join(t.TempDir(), "phone.mov")
	encodeSample(t, path,
		"-f", "lavfi", "-i", "color=blue:s=96x64:d=0.3",
		"-f", "lavfi", "-i", "sine=frequency=440:duration=0.3",
		"-c:v", "libx265", "-x265-params", "pools=1:log-level=error", "-c:a", "aac")
	out, err := Process(t.Context(), path, "video", "phone.mov", "video/quicktime")
	if err != nil || out.MIME != "video/mp4" || out.Duration == nil || *out.Duration <= 0 || *out.Duration >= 1 ||
		out.Width == nil || *out.Width != 96 || out.Height == nil || *out.Height != 64 {
		t.Fatalf("unexpected normalized video: %+v %v", out, err)
	}
	if data, err := os.ReadFile(out.Preview); err != nil || !bytes.HasPrefix(data, []byte{0xff, 0xd8}) {
		t.Fatal("missing JPEG poster")
	}
	info, err := probe(t.Context(), out.Content, "mov", 15)
	if err != nil || len(info.Streams) != 2 || info.Streams[0].Codec != "h264" || info.Streams[1].Codec != "aac" {
		t.Fatalf("incorrect streams: %v %v", info.Streams, err)
	}
	original, err := Process(t.Context(), path, "file", "phone.mov", "video/quicktime")
	if err != nil || original.Content != path || original.Preview != "" {
		t.Fatal("file upload was transcoded", err)
	}
}

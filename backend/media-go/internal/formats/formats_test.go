package formats

import (
	"archive/zip"
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"testing"
)

func TestPreflight(t *testing.T) {
	for kind, maxMiB := range map[string]int64{"file": 100, "photo": 20, "video": 100, "voice": 10, "avatar": 5} {
		for _, size := range []int64{0, maxMiB*mib + 1} {
			if err := Validate(size, kind, "sample.bin", "unknown"); err != Rejected("invalid_size") {
				t.Errorf("%s %d: %v", kind, size, err)
			}
		}
	}
	for _, tc := range []struct {
		kind, name, mime string
		valid            bool
	}{
		{"avatar", "test.JPG", " IMAGE/JPEG ; param=1", true},
		{"photo", "x.heif", "application/octet-stream", true},
		{"photo", "x.mp4", "video/mp4", false},
		{"photo", "x.jpg", "image/webp", false},
		{"photo", "x.svg", "image/svg+xml", false},
		{"video", "x.png", "image/png", false},
		{"video", "x.mov", "video/quicktime", true},
		{"voice", "x.webm", "audio/webm", true},
		{"file", "index.html", "text/html", true},
	} {
		err := Validate(limits[tc.kind], tc.kind, tc.name, tc.mime)
		if (err == nil) != tc.valid || (err != nil && err != Rejected("unsupported_type")) {
			t.Errorf("%+v: %v", tc, err)
		}
	}
}

func TestDownloadUsesScannedFile(t *testing.T) {
	path := filepath.Join(t.TempDir(), "input")
	if err := os.WriteFile(path, []byte("<svg/>"), 0600); err != nil {
		t.Fatal(err)
	}
	result, err := Process(t.Context(), path, "file", "download.svg", "image/svg+xml")
	if err != nil || result.MIME != "application/octet-stream" || result.Content != path || result.Preview != "" {
		t.Fatalf("%v %v", result, err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err = Process(ctx, path, "file", "x", "x"); err != context.Canceled {
		t.Fatal(err)
	}
	for _, tc := range []struct{ kind, name, mime string }{
		{"voice", "voice", "audio/webm"}, {"voice", "voice", "audio/mp4"}, {"video", "movie.mp4", "video/mp4"},
	} {
		if _, err = Process(t.Context(), path, tc.kind, tc.name, tc.mime); err != Rejected("invalid_media") {
			t.Errorf("%s: %v", tc.mime, err)
		}
	}
}

func TestArchiveMetadata(t *testing.T) {
	var b bytes.Buffer
	z := zip.NewWriter(&b)
	if _, err := z.Create("example"); err != nil {
		t.Fatal(err)
	}
	if err := z.Close(); err != nil {
		t.Fatal(err)
	}
	directory := bytes.Index(b.Bytes(), []byte("PK\x01\x02"))
	end := bytes.Index(b.Bytes(), []byte("PK\x05\x06"))
	for _, tc := range []struct {
		field int
		value uint32
		want  error
	}{
		{directory + 24, 150 * mib, nil},
		{directory + 24, 150*mib + 1, Rejected("archive_limits")},
		{directory + 8, 1, Rejected("encrypted_file")},
		{end + 10, 4097, Rejected("archive_limits")},
		{end + 12, 4*mib + 1, Rejected("archive_limits")},
	} {
		raw := bytes.Clone(b.Bytes())
		binary.LittleEndian.PutUint32(raw[tc.field:], tc.value)
		if err := checkArchive(bytes.NewReader(raw), int64(len(raw))); err != tc.want {
			t.Errorf("%+v: %v", tc, err)
		}
	}
	for _, raw := range [][]byte{b.Bytes(), b.Bytes()[:35], []byte("PK\x03\x04arbitrary non-archive download")} {
		if err := checkArchive(bytes.NewReader(raw), int64(len(raw))); err != nil {
			t.Fatal(err)
		}
	}
}

func TestWaveform(t *testing.T) {
	pcm := make([]byte, bars*2)
	want := func(index, value int) {
		t.Helper()
		w := waveform(pcm)
		if len(w) != 48 || w[index] != value {
			t.Fatalf("expected %d at %d, got %v", value, index, w)
		}
	}
	want(0, 0)
	binary.LittleEndian.PutUint16(pcm, 256)
	want(0, 16) // 15.5 rounds towards the nearest even number
	binary.LittleEndian.PutUint16(pcm, 9)
	binary.LittleEndian.PutUint16(pcm[2:], 558)
	want(0, 0)
	binary.LittleEndian.PutUint16(pcm[2:], 32768)
	want(1, 31)
}

// TestCorpus is the isolated Go half of ops/load/media_formats.py. It reads
// generated data only. It never starts a worker or connects to other services.
func TestCorpus(t *testing.T) {
	root := os.Getenv("SIMPLECHAT_FORMAT_CORPUS")
	if root == "" {
		t.Skip("run ops/load/media_formats.py to generate the comparison set")
	}
	var cases []struct{ ID, Kind, Name, Mime string }
	data, err := os.ReadFile(filepath.Join(root, "cases.json"))
	if err != nil {
		t.Fatal(err)
	}
	if err = json.Unmarshal(data, &cases); err != nil {
		t.Fatal(err)
	}
	for _, tc := range cases {
		t.Run(tc.ID, func(t *testing.T) {
			dir := filepath.Join(root, tc.ID)
			result, err := Process(t.Context(), filepath.Join(dir, "input"), tc.Kind, tc.Name, tc.Mime)
			var rejected Rejected
			if err != nil && !errors.As(err, &rejected) {
				t.Fatal(err)
			}
			out, err := json.Marshal(struct {
				Result
				Rejected Rejected
			}{result, rejected})
			if err != nil {
				t.Fatal(err)
			}
			if err = os.WriteFile(filepath.Join(dir, "go.json"), out, 0600); err != nil {
				t.Fatal(err)
			}
		})
	}
}

// The directory length and count in the end record are deliberately too
// small. The scanner must enforce both limits against the headers themselves.
func TestArchiveBoundsActualDirectory(t *testing.T) {
	le := binary.LittleEndian
	entry := make([]byte, 46)
	copy(entry, "PK\x01\x02")
	check := func(entries []byte, want error) {
		t.Helper()
		var end [22]byte
		copy(end[:], "PK\x05\x06")
		le.PutUint16(end[10:], 1)
		le.PutUint32(end[12:], 46)
		le.PutUint32(end[16:], 4)
		raw := bytes.Join([][]byte{[]byte("PK\x03\x04"), entries, end[:]}, nil)
		if got := checkArchive(bytes.NewReader(raw), int64(len(raw))); got != want {
			t.Fatalf("directory bytes=%d: got %v, want %v", len(entries), got, want)
		}
	}
	check(bytes.Repeat(entry, 4096), nil)
	check(bytes.Repeat(entry, 4097), Rejected("archive_limits"))
	large := append(bytes.Clone(entry), make([]byte, 1024-len(entry))...)
	le.PutUint16(large[32:], uint16(len(large)-len(entry)))
	check(bytes.Repeat(large, 4096), nil)
	check(append(bytes.Repeat(large, 4096), 0), Rejected("archive_limits"))

	// Only the ZIP64 size field is read. An unknown extra field precedes it.
	le.PutUint32(entry[24:], 0xffffffff)
	extra := []byte{2, 0, 1, 0, 9, 1, 0, 8, 0}
	extra = le.AppendUint64(extra, 75*mib)
	le.PutUint16(entry[30:], uint16(len(extra)))
	full := append(bytes.Clone(entry), extra...)
	check(bytes.Repeat(full, 2), nil)
	check(bytes.Repeat(full, 3), Rejected("archive_limits"))
	le.PutUint64(full[len(full)-8:], ^uint64(0))
	check(full, Rejected("archive_limits"))
}

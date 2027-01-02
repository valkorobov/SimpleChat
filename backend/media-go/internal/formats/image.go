package formats

import (
	"context"
	"encoding/binary"
	"encoding/json"
	"io"
	"path/filepath"
)

// libpng normally reads just the first frame of an APNG. Check the animation
// control chunk before IDAT so animated images can't be silently flattened.
func animatedPNG(r io.ReaderAt) bool {
	var chunk [12]byte
	for offset := int64(8); ; {
		if _, err := r.ReadAt(chunk[:], offset); err != nil {
			return false
		}
		switch string(chunk[4:8]) {
		case "acTL":
			return binary.BigEndian.Uint32(chunk[8:]) > 1
		case "IDAT", "IEND":
			return false
		}
		offset += int64(binary.BigEndian.Uint32(chunk[:4])) + 12
	}
}

func image(ctx context.Context, path, kind, ext string, f io.ReaderAt, head []byte) (Result, error) {
	switch ext {
	case ".png":
		if animatedPNG(f) {
			return Result{}, Rejected("invalid_media")
		}
	case ".heic", ".heif":
		if len(head) < 12 || string(head[4:8]) != "ftyp" {
			return Result{}, Rejected("invalid_media")
		}
		switch string(head[8:12]) {
		case "heic", "heix", "hevc", "hevx", "heim", "heis", "hevm", "hevs", "mif1", "msf1":
		default:
			return Result{}, Rejected("invalid_media")
		}
	}
	dir := filepath.Dir(path)
	raw, err := run(ctx, dir, 45, nil, 1024, "media-image", path, ext, kind)
	if err != nil {
		return Result{}, err
	}
	var meta struct {
		Width, Height int
		Alpha         bool
	}
	if err = json.Unmarshal(raw, &meta); err != nil {
		return Result{}, err
	}
	mime := "image/jpeg"
	if meta.Alpha {
		mime = "image/png"
	}
	return Result{
		Content: filepath.Join(dir, "image.out"), Preview: filepath.Join(dir, "preview.jpg"),
		MIME: mime, Width: &meta.Width, Height: &meta.Height,
	}, nil
}

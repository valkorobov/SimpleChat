package formats

import (
	"context"
	"encoding/json"
	"math"
	"os"
	"path/filepath"
	"strconv"
)

// Fixed demuxers only, no playlists or remote protocols. Keep CPU, threads,
// streams and allocations aligned with the Python pipeline.
func limitsAV() []string {
	return []string{"-v", "error", "-max_alloc", "134217728", "-protocol_whitelist", "file", "-max_streams", "12", "-threads", "2"}
}

func ffmpeg(threads string) []string {
	return append([]string{"-nostdin", "-xerror", "-filter_threads", threads}, limitsAV()...)
}

type stream struct {
	Type                    string `json:"codec_type"`
	Codec                   string `json:"codec_name"`
	Width, Height, Channels int
	Disposition             struct {
		Attached int `json:"attached_pic"`
	}
}
type metadata struct {
	Streams []stream
	Format  struct{ Duration string }
}

func probe(ctx context.Context, path, demuxer string, timeout int) (metadata, error) {
	var info metadata
	args := append(limitsAV(), "-f", demuxer, "-show_entries",
		"stream=codec_name,codec_type,width,height,channels:stream_disposition=attached_pic:format=duration",
		"-of", "json", path)
	raw, err := run(ctx, filepath.Dir(path), timeout, nil, 64<<10, "ffprobe", args...)
	if err != nil {
		return info, err
	}
	if json.Unmarshal(raw, &info) != nil {
		return info, Rejected("invalid_media")
	}
	return info, nil
}

func videoInfo(ctx context.Context, path string) (Result, error) {
	info, err := probe(ctx, path, "mov", 20)
	if err != nil {
		return Result{}, err
	}
	duration, err := strconv.ParseFloat(info.Format.Duration, 64)
	if err != nil || math.IsInf(duration, 0) || math.IsNaN(duration) || duration <= 0 {
		return Result{}, Rejected("invalid_media")
	}
	var track *stream
	for _, s := range info.Streams {
		if s.Type != "video" || s.Disposition.Attached != 0 {
			continue
		}
		if track != nil || (s.Codec != "h264" && s.Codec != "hevc") {
			return Result{}, Rejected("unsupported_type")
		}
		track = &s
	}
	if track == nil {
		return Result{}, Rejected("unsupported_type")
	}
	w, h := track.Width, track.Height
	if min(w, h) < 2 || max(w, h) > 8192 || w*h > 34_000_000 {
		return Result{}, Rejected("invalid_size")
	}
	return Result{Width: &w, Height: &h, Duration: &duration, Content: path, MIME: "video/mp4"}, nil
}

func video(ctx context.Context, path string) (Result, error) {
	if _, err := videoInfo(ctx, path); err != nil {
		return Result{}, err
	}
	dir := filepath.Dir(path)
	movie := filepath.Join(dir, "video.mp4")
	args := append(ffmpeg("2"), "-f", "mov", "-i", path,
		"-map", "0:V:0", "-map", "0:a:0?", "-map_metadata", "-1", "-map_chapters", "-1",
		"-vf", `scale=w=min(1920\,iw):h=min(1920\,ih):force_original_aspect_ratio=decrease:force_divisible_by=2`,
		"-c:v", "libx264", "-threads", "2", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
		"-c:a", "aac", "-ac", "2", "-movflags", "+faststart", "-fs", strconv.Itoa(101*mib), movie)
	if _, err := run(ctx, dir, 180, nil, 0, "ffmpeg", args...); err != nil {
		return Result{}, err
	}
	stat, err := os.Stat(movie)
	if err != nil {
		return Result{}, err
	}
	if stat.Size() > 100*mib {
		return Result{}, Rejected("invalid_size")
	}
	// FFmpeg applies the display matrix. Read dimensions and derive the
	// poster from the normalized movie, including for rotated recordings.
	result, err := videoInfo(ctx, movie)
	if err != nil {
		return Result{}, err
	}
	result.Preview = filepath.Join(dir, "preview.jpg")
	args = append([]string{"-nostdin"}, limitsAV()...)
	args = append(args, "-f", "mov", "-i", movie, "-frames:v", "1", "-vf",
		"scale=512:512:force_original_aspect_ratio=decrease", "-threads", "1", result.Preview)
	if _, err = run(ctx, dir, 20, nil, 0, "ffmpeg", args...); err != nil {
		return Result{}, err
	}
	if stat, err = os.Stat(result.Preview); err != nil || stat.Size() == 0 {
		return Result{}, Rejected("invalid_media")
	}
	return result, nil
}

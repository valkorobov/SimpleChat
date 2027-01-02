package formats

import (
	"bytes"
	"context"
	"encoding/binary"
	"math"
	"os"
	"path/filepath"
	"strconv"
)

const (
	sampleRate = 24000
	maxSeconds = 300
	bars       = 48
)

func checkVoice(ctx context.Context, path, demuxer, codec string) error {
	info, err := probe(ctx, path, demuxer, 15)
	if err != nil {
		return err
	}
	if len(info.Streams) != 1 {
		return Rejected("unsupported_type")
	}
	s := info.Streams[0]
	if s.Type != "audio" || s.Codec != codec || (s.Channels != 1 && s.Channels != 2) {
		return Rejected("unsupported_type")
	}
	return nil
}

// Duration and peaks use the same bounded decoded samples, never timestamps.
// Convert to int before negating so PCM -32768 retains its full magnitude.
func waveform(pcm []byte) []int {
	n := len(pcm) / 2
	peaks := make([]int, bars)
	scale := 512
	for i := range peaks {
		for j := i * n / bars; j < (i+1)*n/bars; j++ {
			v := int(int16(binary.LittleEndian.Uint16(pcm[2*j:])))
			peaks[i] = max(peaks[i], v, -v)
		}
		scale = max(scale, peaks[i])
	}
	for i, p := range peaks {
		peaks[i] = int(math.RoundToEven(float64(31*p) / float64(scale)))
	}
	return peaks
}

func voice(ctx context.Context, path, demuxer, codec string) (Result, error) {
	if err := checkVoice(ctx, path, demuxer, codec); err != nil {
		return Result{}, err
	}
	dir := filepath.Dir(path)
	decode := append(ffmpeg("1"), "-f", demuxer, "-i", path, "-map", "0:a:0", "-ac", "1", "-ar", strconv.Itoa(sampleRate),
		"-af", "asetpts=N/SR/TB", "-t", strconv.Itoa(maxSeconds+1), "-f", "s16le", "pipe:1")
	pcm, err := run(ctx, dir, 30, nil, (maxSeconds+1)*sampleRate*2, "ffmpeg", decode...)
	if err != nil {
		return Result{}, err
	}
	if len(pcm) < sampleRate*2 || len(pcm) > maxSeconds*sampleRate*2 {
		return Result{}, Rejected("invalid_duration")
	}
	out := filepath.Join(dir, "voice.m4a")
	encode := append(ffmpeg("1"), "-protocol_whitelist", "pipe,file", "-f", "s16le", "-ar", strconv.Itoa(sampleRate),
		"-ac", "1", "-i", "pipe:0", "-map_metadata", "-1", "-c:a", "aac", "-profile:a", "aac_low",
		"-b:a", "48k", "-movflags", "+faststart", "-fs", strconv.Itoa(4*mib), out)
	if _, err = run(ctx, dir, 45, bytes.NewReader(pcm), 0, "ffmpeg", encode...); err != nil {
		return Result{}, err
	}
	if err = checkVoice(ctx, out, "mov", "aac"); err != nil {
		return Result{}, err
	}
	stat, err := os.Stat(out)
	if err != nil {
		return Result{}, err
	}
	if stat.Size() <= 0 || stat.Size() >= 4*mib {
		return Result{}, Rejected("invalid_size")
	}
	duration := float64(len(pcm)) / (2 * sampleRate)
	return Result{Content: out, MIME: "audio/mp4", Duration: &duration, Waveform: waveform(pcm)}, nil
}

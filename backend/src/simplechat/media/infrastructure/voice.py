"""Decode once to a bounded mono sample buffer. Never trust container timestamps."""

import json
from array import array
from pathlib import Path
from tempfile import TemporaryDirectory

from simplechat.media.domain import MIB, VOICE_TYPES

from .audiovisual import _LIMITS
from .formats import Processed, Rejected, run

RATE = 24000
SECONDS = 300
BARS = 48


def _probe(path: Path, demuxer: str, codec: str) -> None:
    raw = run(
        [
            "ffprobe",
            *_LIMITS,
            "-f",
            demuxer,
            "-show_entries",
            "stream=codec_name,codec_type,channels",
            "-of",
            "json",
            str(path),
        ],
        15,
    )
    streams = json.loads(raw).get("streams", [])
    if (
        len(streams) != 1
        or streams[0].get("codec_type") != "audio"
        or streams[0].get("codec_name") != codec
        or streams[0].get("channels") not in (1, 2)
    ):
        raise Rejected("unsupported_type")


def waveform(pcm: bytes) -> list[int]:
    samples = array("h", pcm)
    peaks = []
    for i in range(BARS):
        chunk = samples[i * len(samples) // BARS : (i + 1) * len(samples) // BARS]
        peaks.append(max(abs(min(chunk)), max(chunk)))
    scale = max(512, max(peaks))
    return [round(31 * peak / scale) for peak in peaks]


def voice(data: bytes, mime: str) -> Processed:
    if mime not in VOICE_TYPES:
        raise Rejected("unsupported_type")
    webm = mime == "audio/webm"
    if not (data.startswith(b"\x1aE\xdf\xa3") if webm else data[4:8] == b"ftyp"):
        raise Rejected("invalid_media")
    demuxer = "matroska" if webm else "mov"
    with TemporaryDirectory(prefix="simplechat-voice-") as directory:
        source = Path(directory) / "input"
        source.write_bytes(data)
        _probe(source, demuxer, "opus" if webm else "aac")
        ffmpeg = ["ffmpeg", "-nostdin", "-xerror", "-filter_threads", "1", *_LIMITS]
        pcm = run(
            [
                *ffmpeg,
                "-f",
                demuxer,
                "-i",
                str(source),
                "-map",
                "0:a:0",
                "-ac",
                "1",
                "-ar",
                str(RATE),
                "-af",
                "asetpts=N/SR/TB",
                "-t",
                str(SECONDS + 1),
                "-f",
                "s16le",
                "pipe:1",
            ],
            30,
        )
        if not RATE * 2 <= len(pcm) <= SECONDS * RATE * 2:
            raise Rejected("invalid_duration")
        output = Path(directory) / "voice.m4a"
        run(
            [
                *ffmpeg,
                "-protocol_whitelist",
                "pipe,file",
                "-f",
                "s16le",
                "-ar",
                str(RATE),
                "-ac",
                "1",
                "-i",
                "pipe:0",
                "-map_metadata",
                "-1",
                "-c:a",
                "aac",
                "-profile:a",
                "aac_low",
                "-b:a",
                "48k",
                "-movflags",
                "+faststart",
                "-fs",
                str(4 * MIB),
                str(output),
            ],
            45,
            data=pcm,
        )
        _probe(output, "mov", "aac")
        if not 0 < output.stat().st_size < 4 * MIB:
            raise Rejected("invalid_size")
        return Processed(
            output.read_bytes(), "audio/mp4", duration=len(pcm) / (2 * RATE), waveform=waveform(pcm)
        )

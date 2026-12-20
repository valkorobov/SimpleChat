"""Use fixed demuxers, local files and bounded decodes; never dereference playlists."""

import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory

from simplechat.media.domain import MIB

from .formats import Processed, Rejected, run

_LIMITS = [
    "-v",
    "error",
    "-max_alloc",
    str(128 * MIB),
    "-protocol_whitelist",
    "file",
    "-max_streams",
    "12",
    "-threads",
    "2",
]


def _probe(source: Path) -> tuple[int, int, float]:
    data = run(
        [
            "ffprobe",
            *_LIMITS,
            "-f",
            "mov",
            "-show_entries",
            "stream=codec_name,codec_type,width,height:stream_disposition=attached_pic:format=duration",
            "-of",
            "json",
            str(source),
        ],
        20,
    )
    try:
        info = json.loads(data)
        duration = float(info["format"]["duration"])
        if not math.isfinite(duration) or duration <= 0:
            raise Rejected("invalid_media")
        videos = [
            s
            for s in info["streams"]
            if s["codec_type"] == "video" and not s["disposition"]["attached_pic"]
        ]
        if len(videos) != 1 or videos[0]["codec_name"] not in ("h264", "hevc"):
            raise Rejected("unsupported_type")
        width, height = int(videos[0]["width"]), int(videos[0]["height"])
        if min(width, height) < 2 or max(width, height) > 8192 or width * height > 34_000_000:
            raise Rejected("invalid_size")
        return width, height, duration
    except Rejected:
        raise
    except (ValueError, TypeError, KeyError) as error:
        raise Rejected("invalid_media") from error


def audiovisual(data: bytes) -> Processed:
    if data[4:8] != b"ftyp":
        raise Rejected("invalid_media")
    with TemporaryDirectory(prefix="simplechat-") as directory:
        source = Path(directory) / "input"
        source.write_bytes(data)
        _probe(source)
        ffmpeg = [
            "ffmpeg",
            "-nostdin",
            "-xerror",
            "-filter_threads",
            "2",
            *_LIMITS,
            "-f",
            "mov",
            "-i",
            str(source),
        ]
        # ffmpeg applies the display matrix before scaling. Re-probe the normalized
        # file so portrait dimensions reflect the actual display orientation.
        movie = Path(directory) / "video.mp4"
        poster = Path(directory) / "preview.jpg"
        run(
            [
                *ffmpeg,
                "-map",
                "0:V:0",
                "-map",
                "0:a:0?",
                "-map_metadata",
                "-1",
                "-map_chapters",
                "-1",
                "-vf",
                "scale=w=min(1920\\,iw):h=min(1920\\,ih):force_original_aspect_ratio=decrease:force_divisible_by=2",
                "-c:v",
                "libx264",
                "-threads",
                "2",
                "-preset",
                "veryfast",
                "-crf",
                "23",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-ac",
                "2",
                "-movflags",
                "+faststart",
                "-fs",
                str(101 * MIB),
                str(movie),
            ],
            180,
        )
        if movie.stat().st_size > 100 * MIB:
            raise Rejected("invalid_size")
        width, height, duration = _probe(movie)
        run(
            [
                "ffmpeg",
                "-nostdin",
                *_LIMITS,
                "-f",
                "mov",
                "-i",
                str(movie),
                "-frames:v",
                "1",
                "-vf",
                "scale=512:512:force_original_aspect_ratio=decrease",
                "-threads",
                "1",
                str(poster),
            ],
            20,
        )
        if not poster.is_file() or not poster.stat().st_size:
            raise Rejected("invalid_media")
        return Processed(
            movie.read_bytes(), "video/mp4", poster.read_bytes(), width, height, duration
        )

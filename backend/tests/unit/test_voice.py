import subprocess
from pathlib import Path

import pytest

from simplechat.media.infrastructure.formats import Rejected
from simplechat.media.infrastructure.voice import voice


def silence(path: Path, duration: float, tracks: int = 1) -> bytes:
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=mono",
            "-t",
            str(duration),
            *(["-map", "0:a"] * tracks),
            "-metadata",
            "title=private-recording-title",
            "-c:a",
            "libopus" if path.suffix == ".webm" else "aac",
            str(path),
        ],
        timeout=30,
        check=True,
    )
    return path.read_bytes()


@pytest.mark.parametrize("duration", [1, 300])
def test_voice_accepts_inclusive_decoded_limits(tmp_path: Path, duration: int) -> None:
    result = voice(silence(tmp_path / "voice.webm", duration), "audio/webm")
    assert result.duration == duration
    assert result.mime == "audio/mp4"
    assert result.waveform == [0] * 48
    assert result.preview is None
    assert b"private-recording-title" not in result.content


@pytest.mark.parametrize("duration", [0.98, 300.1])
def test_voice_rejects_outside_limits_without_truncating(tmp_path: Path, duration: float) -> None:
    with pytest.raises(Rejected, match="invalid_duration"):
        voice(silence(tmp_path / "voice.webm", duration), "audio/webm")


def test_aac_and_incompatible_containers(tmp_path: Path) -> None:
    source = silence(tmp_path / "voice.m4a", 1.5)
    result = voice(source, "audio/mp4")
    assert result.duration == pytest.approx(1.5, abs=0.05)
    assert b"private-recording-title" not in result.content
    with pytest.raises(Rejected, match="invalid_media"):
        voice(source, "audio/webm")
    with pytest.raises(Rejected):
        voice(source[:24], "audio/mp4")
    with pytest.raises(Rejected, match="unsupported_type"):
        voice(silence(tmp_path / "duplicate.m4a", 2, tracks=2), "audio/mp4")

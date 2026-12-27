"""Strict media formats for inline rendering and bounded checks for generic downloads."""

import os
import shutil
import subprocess
from dataclasses import dataclass
from io import BytesIO
from zipfile import BadZipFile, ZipFile

from simplechat.media.domain import MIB


class Rejected(ValueError):
    """Permanent validation failure. The reason is safe to show to the uploader."""


@dataclass(frozen=True, slots=True)
class Processed:
    content: bytes
    mime: str
    preview: bytes | None = None
    width: int | None = None
    height: int | None = None
    duration: float | None = None
    waveform: list[int] | None = None


IMAGES = {
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
    ".png": "PNG",
    ".webp": "WEBP",
    ".heic": "HEIF",
    ".heif": "HEIF",
}
VIDEO = {".mp4", ".mov"}
TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".png": "image/png",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
}


def canonical_type(ext: str, mime: str) -> str:
    expected = TYPES.get(ext)
    if not expected or mime.partition(";")[0].strip().lower() not in (
        expected,
        "application/octet-stream",
    ):
        raise Rejected("unsupported_type")
    return expected


def run(args: list[str], timeout: int, *, data: bytes | None = None) -> bytes:
    # Linux production workers use an OS limit in addition to the decoders' own caps.
    # Avoid preexec_fn: uploads are processed on worker threads.
    if limiter := shutil.which("prlimit"):
        args = [limiter, "--as=2147483648", "--fsize=105906176", f"--cpu={timeout}", "--", *args]
    try:
        return subprocess.run(
            args,
            timeout=timeout,
            check=True,
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={"PATH": os.environ["PATH"], "LC_ALL": "C"},
        ).stdout
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        raise Rejected("invalid_media") from error


def check_archive_limits(data: bytes) -> None:
    # Detect ZIP by content, including formats such as EPUB. ClamAV scans the
    # bytes and enforces its own limits for nested, encrypted and other formats.
    # Limit the size of the central directory before reading any member metadata.
    if not data.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return
    end = data.rfind(b"PK\x05\x06", max(0, len(data) - 65535 - 22))
    if end < 0 or len(data) - end < 22:
        return
    records = int.from_bytes(data[end + 10 : end + 12], "little")
    directory_size = int.from_bytes(data[end + 12 : end + 16], "little")
    if records > 4096 or directory_size > 4 * MIB:
        raise Rejected("archive_limits")
    try:
        # Never decompress an archive in the application or open a member path.
        with ZipFile(BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > 4096 or sum(i.file_size for i in entries) > 150 * MIB:
                raise Rejected("archive_limits")
            if any(i.flag_bits & 1 for i in entries):
                raise Rejected("encrypted_file")
    except (BadZipFile, UnicodeError, NotImplementedError):
        # A matching prefix alone does not make an arbitrary binary a ZIP.
        return

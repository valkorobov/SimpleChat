"""The filename, declared media type and decoded container must agree."""

import codecs
import os
import shutil
import subprocess
import zlib
from dataclasses import dataclass
from io import BytesIO
from time import monotonic
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile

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


IMAGES = {
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
    ".png": "PNG",
    ".webp": "WEBP",
    ".heic": "HEIF",
    ".heif": "HEIF",
}
VIDEO = {".mp4", ".mov"}
AUDIO = {".mp3", ".m4a", ".ogg", ".wav"}
OFFICE = {".docx": "word/document.xml", ".xlsx": "xl/workbook.xml", ".pptx": "ppt/presentation.xml"}
TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".png": "image/png",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
    ".wav": "audio/wav",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".zip": "application/zip",
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".odt": "application/vnd.oasis.opendocument.text",
    ".ods": "application/vnd.oasis.opendocument.spreadsheet",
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


def _archive(data: bytes, ext: str, mime: str) -> None:
    if not data.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        raise Rejected("invalid_archive")
    # ZipFile materializes the central directory eagerly. Bound that allocation
    # before opening it, then check actual entries and uncompressed bytes below.
    end = data.rfind(b"PK\x05\x06", max(0, len(data) - 65535 - 22))
    if end < 0 or len(data) - end < 22:
        raise Rejected("invalid_archive")
    records = int.from_bytes(data[end + 10 : end + 12], "little")
    directory_size = int.from_bytes(data[end + 12 : end + 16], "little")
    if records > 4096 or directory_size > 4 * MIB:
        raise Rejected("archive_limits")
    deadline = monotonic() + 15
    try:
        with ZipFile(BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > 4096 or sum(i.file_size for i in entries) > 150 * MIB:
                raise Rejected("archive_limits")
            names = {i.filename for i in entries}
            if len(names) != len(entries):
                raise Rejected("invalid_archive")
            for entry in entries:
                if entry.flag_bits & 1:
                    raise Rejected("encrypted_file")
                if entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED):
                    raise Rejected("invalid_archive")
                # Read incrementally to verify CRC. Never extract paths or trust member names.
                with archive.open(entry) as stream:
                    while stream.read(MIB):
                        if monotonic() > deadline:
                            raise Rejected("archive_limits")
            if ext in OFFICE:
                if not {"[Content_Types].xml", OFFICE[ext]} <= names:
                    raise Rejected("invalid_archive")
            elif ext in {".odt", ".ods"}:
                if (
                    not {"mimetype", "content.xml"} <= names
                    or archive.getinfo("mimetype").file_size > 128
                ):
                    raise Rejected("invalid_archive")
                if archive.read("mimetype") != mime.encode():
                    raise Rejected("invalid_archive")
    except (BadZipFile, RuntimeError, EOFError, UnicodeError, zlib.error) as error:
        raise Rejected("invalid_archive") from error


def document(data: bytes, ext: str, mime: str) -> None:
    if ext in (".txt", ".csv"):
        if data.startswith(b"%PDF-"):
            raise Rejected("unsupported_type")
        try:
            # Validate an entire large text file without materialising a second full copy.
            decoder = codecs.getincrementaldecoder("utf-8-sig")()
            for pos in range(0, len(data), MIB):
                chunk = decoder.decode(data[pos : pos + MIB], final=pos + MIB >= len(data))
                if "\x00" in chunk:
                    raise Rejected("unsupported_type")
        except UnicodeDecodeError as error:
            raise Rejected("unsupported_type") from error
    elif ext == ".pdf":
        if not data.startswith(b"%PDF-"):
            raise Rejected("unsupported_type")
        info = run(["pdfinfo", "-"], 20, data=data)
        if not any(
            line.startswith(b"Encrypted:") and line.split()[1:2] == [b"no"]
            for line in info.splitlines()
        ):
            raise Rejected("encrypted_file")
    else:
        _archive(data, ext, mime)

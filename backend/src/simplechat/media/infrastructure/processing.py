"""Verify an immutable upload. Only an explicit clean scanner reply permits decoding."""

import os
import socket
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps
from pillow_heif import register_heif_opener

from simplechat.media.domain import FILE_MIME, LIMITS

from .audiovisual import audiovisual
from .formats import (
    IMAGES,
    VIDEO,
    canonical_type,
    check_archive_limits,
)
from .formats import Processed as Processed
from .formats import Rejected as Rejected
from .voice import voice

register_heif_opener()


def _scan(data: bytes) -> None:
    # ClamD INSTREAM uses network-order lengths and a terminating empty chunk.
    address = (
        os.getenv("SIMPLECHAT_CLAMAV_HOST", "clamav"),
        int(os.getenv("SIMPLECHAT_CLAMAV_PORT", "3310")),
    )
    with socket.create_connection(address, timeout=5) as conn:
        conn.settimeout(130)
        conn.sendall(b"zINSTREAM\0")
        for offset in range(0, len(data), 65536):
            part = memoryview(data)[offset : offset + 65536]
            conn.sendall(len(part).to_bytes(4, "big"))
            conn.sendall(part)
        conn.sendall(bytes(4))
        reply = bytearray()
        while b"\0" not in reply and len(reply) < 4096:
            packet = conn.recv(4096 - len(reply))
            if not packet:
                break
            reply.extend(packet)
    if reply.endswith(b" FOUND\0"):
        raise Rejected("unsafe_content")
    if reply != b"stream: OK\0":
        raise OSError("scanner_unavailable")


def _image(data: bytes, kind: str, ext: str) -> Processed:
    try:
        with Image.open(BytesIO(data), formats=[IMAGES[ext]]) as source:
            if source.width * source.height > 50_000_000 or max(source.size) > 16384:
                raise Rejected("invalid_size")
            if getattr(source, "is_animated", False) and source.format != "HEIF":
                raise Rejected("invalid_media")
            source.load()
            oriented = ImageOps.exif_transpose(source)
            transparent = "A" in oriented.getbands() or "transparency" in oriented.info
            mode = "RGBA" if transparent else "RGB"
            image = oriented.convert(mode)
    except Rejected:
        raise
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as error:
        raise Rejected("invalid_media") from error
    image.info.clear()
    if kind == "avatar":
        image = ImageOps.fit(image, (512, 512), method=Image.Resampling.LANCZOS)
    else:
        image.thumbnail((4096, 4096), Image.Resampling.LANCZOS)
    width, height = image.size
    content = BytesIO()
    image.save(content, "PNG" if transparent else "JPEG", quality=90)
    image.thumbnail((512, 512), Image.Resampling.LANCZOS)
    preview = BytesIO()
    background = Image.new("RGB", image.size, "white")
    background.paste(image, mask=image.getchannel("A") if transparent else None)
    background.save(preview, "JPEG", quality=82)
    return Processed(
        content.getvalue(),
        "image/png" if transparent else "image/jpeg",
        preview.getvalue(),
        width,
        height,
    )


def process(data: bytes, kind: str, filename: str, mime: str) -> Processed:
    if not data or len(data) > LIMITS.get(kind, 0):
        raise Rejected("invalid_size")
    if kind == "voice":
        _scan(data)
        return voice(data, mime)
    if kind == "file":
        # Preserve the original irrespective of the name or declared MIME type.
        # A file is always a download, never input to an inline media decoder.
        _scan(data)
        check_archive_limits(data)
        return Processed(data, FILE_MIME)
    ext = Path(filename).suffix.lower()
    canonical_type(ext, mime)
    if (kind in ("photo", "avatar") and ext not in IMAGES) or (
        kind == "video" and ext not in VIDEO
    ):
        raise Rejected("unsupported_type")
    _scan(data)
    if ext in IMAGES:
        return _image(data, kind, ext)
    return audiovisual(data)

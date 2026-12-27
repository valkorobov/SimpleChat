"""Use real decoders and the S3 signer. Isolate only the network-dependent scanner."""

import json
import subprocess
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit
from zipfile import ZIP_BZIP2, ZIP_DEFLATED, ZipFile

import pytest
from PIL import Image

from simplechat.file_delivery.api import ObjectResponse, serve
from simplechat.file_delivery.application import File
from simplechat.media.domain import FILE_MIME, MIB
from simplechat.media.infrastructure import processing
from simplechat.media.infrastructure.processing import Rejected, process
from simplechat.media.infrastructure.storage import Storage


@pytest.fixture
def scanner(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    scanner = MagicMock()
    scanner.recv.return_value = b"stream: OK\0"
    monkeypatch.setattr(processing.socket, "create_connection", lambda *a, **kw: scanner)
    scanner.__enter__.return_value = scanner
    return scanner


def test_conditional_s3_put_signs_the_external_origin_and_required_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key, value in {
        "ENDPOINT": "http://minio:9000",
        "PUBLIC_ENDPOINT": "https://localhost:8443",
        "ACCESS_KEY": "local-testing",
        "SECRET_KEY": "local-test-key",
        "BUCKET": "simplechat-media",
    }.items():
        monkeypatch.setenv("SIMPLECHAT_S3_" + key, value)
    storage = Storage.from_env()
    assert storage
    url, headers = storage.presign("incoming/test")
    parsed = urlsplit(url)
    assert parsed.scheme == "https" and parsed.netloc == "localhost:8443"
    assert parsed.path == "/simplechat-media/incoming/test"
    query = parse_qs(parsed.query)
    assert query["X-Amz-Expires"] == ["600"]
    assert query["X-Amz-SignedHeaders"] == ["host;if-none-match"]
    assert headers == {"If-None-Match": "*"}


def test_only_complete_clean_antivirus_reply_allows_any_file(scanner: MagicMock) -> None:
    def submit() -> bytes:
        return process(b"hello", "file", "note.txt", "text/plain").content

    scanner.recv.side_effect = [b"stream: O", b"K\0"]
    assert submit() == b"hello"
    wire = b"".join(call.args[0] for call in scanner.sendall.call_args_list)
    assert wire == b"zINSTREAM\0\x00\x00\x00\x05hello\0\0\0\0"
    scanner.recv.side_effect = [b"stream: Sample FOUND\0"]
    with pytest.raises(Rejected, match="unsafe_content"):
        submit()
    for failure in ([b"stream: OK", b""], [b"internal error\0"], [TimeoutError()]):
        scanner.recv.side_effect = failure
        with pytest.raises(OSError):
            submit()


@pytest.mark.parametrize(
    ("kind", "limit"), [("photo", 20), ("avatar", 5), ("video", 100), ("file", 100)]
)
def test_zero_and_over_limit_rejected_before_scan(
    kind: str, limit: int, scanner: MagicMock
) -> None:
    for length in (0, limit * MIB + 1):
        with pytest.raises(Rejected, match="invalid_size"):
            process(bytes(length), kind, "image.png", "image/png")
    scanner.sendall.assert_not_called()


def picture(fmt: str, mode: str = "RGB") -> bytes:
    buf = BytesIO()
    image = Image.new(mode, (640, 320), "green")
    exif = Image.Exif()
    exif[274] = 6
    exif[315] = "Sensitive Author"
    image.save(buf, fmt, exif=exif)
    return buf.getvalue()


def test_orientation_metadata_preview_and_original_download(scanner: MagicMock) -> None:
    raw = picture("JPEG")
    result = process(raw, "photo", "portrait.JPG", "image/jpeg")
    assert (result.width, result.height, result.mime) == (320, 640, "image/jpeg")
    with Image.open(BytesIO(result.content)) as photo:
        assert not photo.getexif() and photo.size == (320, 640)
    assert result.preview is not None
    with Image.open(BytesIO(result.preview)) as preview:
        assert preview.format == "JPEG" and max(preview.size) <= 512
        assert not preview.getexif()
    original = process(raw, "file", "portrait.jpg", "application/octet-stream")
    assert original.content == raw and original.preview is None
    avatar = process(picture("PNG", "RGBA"), "avatar", "avatar.png", "image/png")
    assert avatar.mime == "image/png"
    with Image.open(BytesIO(avatar.content)) as image:
        assert image.mode == "RGBA" and image.size == (512, 512) and not image.getexif()


@pytest.mark.parametrize(("fmt", "suffix"), [("WEBP", "webp"), ("HEIF", "heic")])
def test_photo_delivery_does_not_require_browser_codec_support(
    fmt: str, suffix: str, scanner: MagicMock
) -> None:
    result = process(picture(fmt), "photo", "phone." + suffix, "image/" + suffix)
    assert result.mime == "image/jpeg" and result.preview
    with Image.open(BytesIO(result.content)) as image:
        assert image.format == "JPEG" and not image.getexif()


def test_disguised_or_unsupported_inline_uploads_are_rejected(scanner: MagicMock) -> None:
    jpeg = picture("JPEG")
    for data, kind, name, mime in [
        (jpeg, "photo", "fake.png", "image/png"),
        (jpeg, "photo", "pic.jpg", "image/webp"),
        (jpeg, "avatar", "text.txt", "text/plain"),
        (b"not a video", "video", "video.mp4", "video/mp4"),
        (b"<svg/>", "avatar", "active.svg", "image/svg+xml"),
        (b"data", "video", "file.exe", "application/octet-stream"),
    ]:
        with pytest.raises(Rejected):
            process(data, kind, name, mime)


@pytest.mark.parametrize(
    ("name", "mime"),
    [
        ("README", "application/octet-stream"),
        (".config", "text/plain"),
        ("unknown.custom", "application/x-example"),
        ("index.html", "text/html"),
        ("active.svg", "image/svg+xml"),
        ("binary.txt", "text/plain"),
        ("table.csv", "text/csv"),
        ("program.exe", "application/octet-stream"),
        ("book.pdf", "application/pdf"),
        ("archive.zip", "application/zip"),
        ("photo.jpg", "image/jpeg"),
        ("video.mp4", "video/mp4"),
    ],
)
def test_any_clean_bytes_are_download_only(name: str, mime: str, scanner: MagicMock) -> None:
    data = b"\x00\xff\x80arbitrary bytes"
    result = process(data, "file", name, mime)
    assert result == processing.Processed(data, FILE_MIME)
    assert bytes(scanner.sendall.call_args_list[2].args[0]) == data


async def test_active_file_content_cannot_be_rendered_inline_even_for_old_metadata() -> None:
    data = b"<svg xmlns='http://www.w3.org/2000/svg'/>"
    service = MagicMock()
    service.open_stream.return_value = (BytesIO(data), len(data))
    item = File("key", 'схема;".svg', "image/svg+xml", len(data), "file", False)
    response = await serve(service, item, "bytes=0-1")
    assert isinstance(response, ObjectResponse) and response.status_code == 200
    assert b"".join([part async for part in response.blocks()]) == data
    assert response.headers["content-type"] == FILE_MIME
    assert response.headers["content-disposition"] == (
        "attachment; filename*=UTF-8''%D1%81%D1%85%D0%B5%D0%BC%D0%B0%3B%22.svg"
    )
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in response.headers["content-security-policy"]
    assert "accept-ranges" not in response.headers


def test_antivirus_failures_reject_files_regardless_of_extension(scanner: MagicMock) -> None:
    for finding in ("Heuristics.Encrypted.Doc", "Heuristics.Limits.Exceeded", "Test"):
        scanner.recv.return_value = f"stream: {finding} FOUND\0".encode()
        with pytest.raises(Rejected, match="unsafe_content"):
            process(b"arbitrary", "file", "unknown", FILE_MIME)
    scanner.recv.return_value = b""
    with pytest.raises(OSError, match="scanner_unavailable"):
        process(b"arbitrary", "file", "unknown", FILE_MIME)


@pytest.mark.parametrize("compression", [ZIP_DEFLATED, ZIP_BZIP2])
def test_archive_checks_follow_bytes_not_filename(scanner: MagicMock, compression: int) -> None:
    pdf = picture("PDF")
    assert process(pdf, "file", "book.pdf", "application/pdf").content == pdf
    buf = BytesIO()
    with ZipFile(buf, "w", compression=compression) as archive:
        archive.writestr("a.txt", "раз два три")
    raw = buf.getvalue()
    for name in ("a.zip", "a.docx", "document.epub", "archive"):
        assert process(raw, "file", name, FILE_MIME).content == raw
    encrypted = bytearray(raw)
    encrypted[6] |= 1
    encrypted[encrypted.index(b"PK\x01\x02") + 8] |= 1
    with pytest.raises(Rejected, match="encrypted_file"):
        process(bytes(encrypted), "file", "archive.dat", FILE_MIME)
    excessive = bytearray(raw)
    directory = raw.index(b"PK\x01\x02")
    excessive[directory + 24 : directory + 28] = (151 * MIB).to_bytes(4, "little")
    with pytest.raises(Rejected, match="archive_limits"):
        process(bytes(excessive), "file", "archive.dat", FILE_MIME)


def test_hevc_movie_becomes_h264_with_audio_and_poster(tmp_path: Path, scanner: MagicMock) -> None:
    source = tmp_path / "phone.mov"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=blue:s=96x64:d=0.3",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=0.3",
            "-c:v",
            "libx265",
            "-x265-params",
            "pools=1:log-level=error",
            "-c:a",
            "aac",
            str(source),
        ],
        check=True,
        timeout=20,
    )
    raw = source.read_bytes()
    result = process(raw, "video", "phone.mov", "video/quicktime")
    assert result.mime == "video/mp4" and result.duration and 0 < result.duration < 1
    assert (result.width, result.height) == (96, 64) and result.preview
    with Image.open(BytesIO(result.preview)) as poster:
        assert poster.format == "JPEG"
    output = tmp_path / "result.mp4"
    output.write_bytes(result.content)
    streams = json.loads(
        subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "stream=codec_name",
                "-of",
                "json",
                str(output),
            ],
            timeout=10,
        )
    )["streams"]
    assert [s["codec_name"] for s in streams] == ["h264", "aac"]
    assert process(raw, "file", "phone.mov", "video/quicktime").content == raw


def test_storage_rejects_an_incorrect_s3_content_range_before_streaming() -> None:
    body = BytesIO(b"abc")
    client = MagicMock()
    client.get_object.return_value = {
        "ContentRange": "bytes 0-2/9",
        "ContentLength": 3,
        "Body": body,
    }
    storage = Storage("bucket", client, None)
    with pytest.raises(OSError, match="unexpected_object_range"):
        storage.open_stream("video", (3, 5))
    client.get_object.assert_called_once_with(Bucket="bucket", Key="video", Range="bytes=3-5")
    assert body.closed

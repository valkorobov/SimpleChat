"""Chat's signed uploads and File Delivery fallback. Go tests own decoding and scanning."""

from io import BytesIO
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest

from simplechat.file_delivery.api import ObjectResponse, serve
from simplechat.file_delivery.application import File
from simplechat.media.domain import FILE_MIME
from simplechat.media.infrastructure.storage import Storage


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

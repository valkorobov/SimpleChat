from dataclasses import replace
from io import BytesIO

import pytest
from starlette.requests import ClientDisconnect

from simplechat.file_delivery.api import BLOCK, serve
from simplechat.file_delivery.application import File
from simplechat.shared.errors import AppError

VIDEO = File("objects/example/content", "clip.mp4", "video/mp4", BLOCK * 2 + 5, "video", False)


class Object(BytesIO):
    def __init__(self, content: bytes, size: int | None = None):
        super().__init__(content)
        self.size = size if size is not None else len(content)
        self.reads = []
        self.requests = []

    def open_stream(self, key: str, interval: tuple[int, int] | None):
        self.requests.append((key, interval))
        return self, self.size

    def read(self, size: int = -1):
        self.reads.append(size)
        return super().read(size)


async def receive():
    raise AssertionError("ASGI 2.4 uses send errors for disconnects")


SCOPE = {"type": "http", "asgi": {"spec_version": "2.4"}}


async def test_backpressure_and_cleanup_after_disconnect():
    body = Object(b"a" * VIDEO.size)
    response = await serve(body, VIDEO)
    assert not body.reads

    async def cancel(event):
        if event["type"] == "http.response.body":
            assert event["body"] == b"a" * BLOCK
            raise OSError("disconnected")

    with pytest.raises(ClientDisconnect):
        await response(SCOPE, receive, cancel)
    assert body.closed and body.reads == [BLOCK]


async def test_incomplete_stream_aborts_without_sending_a_final_block():
    body = Object(b"a", VIDEO.size)
    response = await serve(body, VIDEO)
    sent = []

    async def send(event):
        sent.append(event)

    with pytest.raises(ClientDisconnect):
        await response(SCOPE, receive, send)
    assert sent[-1]["more_body"] and body.closed


async def test_ranges_are_checked_before_opening_and_before_sending_headers():
    body = Object(b"1234")
    invalid = await serve(body, VIDEO, "bytes=0-1,2-3")
    assert invalid.status_code == 416 and not body.requests
    assert invalid.headers["Content-Range"] == f"bytes */{VIDEO.size}"
    response = await serve(body, VIDEO, "bytes=-4")
    assert response.status_code == 206 and response.headers["Content-Length"] == "4"
    assert body.requests == [(VIDEO.key, (VIDEO.size - 4, VIDEO.size - 1))]
    assert (
        response.headers["Content-Range"] == f"bytes {VIDEO.size - 4}-{VIDEO.size - 1}/{VIDEO.size}"
    )

    async def send(event):
        pass

    await response(SCOPE, receive, send)
    assert body.closed and body.reads == [4]
    short = Object(b"123")
    with pytest.raises(AppError, match="storage_unavailable"):
        await serve(short, VIDEO, "bytes=0-3")
    assert short.closed and not short.reads


async def test_preview_uses_its_own_length_and_files_are_served_as_downloads():
    preview = replace(VIDEO, preview=True, mime="image/jpeg")
    body = Object(b"preview")
    response = await serve(body, preview, "bytes=1-2")
    assert response.status_code == 200 and response.headers["Content-Length"] == "7"
    assert body.requests == [(preview.key, None)]
    body.close()
    file = replace(VIDEO, name="файл\r\n.html", kind="file", mime="text/html", size=1)
    body = Object(b"x")
    response = await serve(body, file)
    assert response.headers["Content-Type"] == "application/octet-stream"
    assert "%0D%0A" in response.headers["Content-Disposition"]
    assert "sandbox" in response.headers["Content-Security-Policy"]
    body.close()

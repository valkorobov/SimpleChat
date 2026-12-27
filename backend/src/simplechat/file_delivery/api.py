import re
from collections.abc import AsyncIterator, Callable
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import UUID

from anyio import to_thread
from fastapi import APIRouter, Depends, Header, Response
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from simplechat.file_delivery.application import Body, File, Objects, Resolve
from simplechat.shared import telemetry
from simplechat.shared.errors import AppError

BLOCK = 128 * 1024


class ObjectResponse(StreamingResponse):
    """The S3 body must close even if the client leaves before the first block."""

    def __init__(self, body: Body, length: int, status: int, headers: dict[str, str], mime: str):
        self.body_stream = body
        self.length = length
        headers["Content-Length"] = str(length)
        super().__init__(self.blocks(), status_code=status, headers=headers, media_type=mime)

    async def blocks(self) -> AsyncIterator[bytes]:
        remaining = self.length
        try:
            while remaining:
                data = await to_thread.run_sync(self.body_stream.read, min(remaining, BLOCK))
                if not data or len(data) > remaining:
                    raise OSError("incomplete_download")
                remaining -= len(data)
                yield data
        except Exception as exc:
            telemetry.failure("file.stream", exc)
            raise OSError("incomplete_download") from None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.body_stream.close()


def byte_range(header: str, size: int) -> tuple[int, int] | None:
    match = re.fullmatch(r"bytes=([0-9]{0,18})-([0-9]{0,18})", header)
    if not match:
        return None
    left, right = match.groups()
    if not left:
        suffix = int(right or 0)
        return (max(0, size - suffix), size - 1) if suffix else None
    start = int(left)
    end = min(size - 1, int(right)) if right else size - 1
    return (start, end) if start <= end else None


async def serve(store: Objects | None, item: File, header: str | None = None) -> Response:
    if store is None:
        raise AppError("storage_unavailable", 503)
    status = 200
    headers = {"Cross-Origin-Resource-Policy": "same-origin"}
    interval = None
    mime = item.mime
    if item.kind == "file":
        # Old records may still carry a browser-interpretable content type.
        mime = "application/octet-stream"
        headers["X-Content-Type-Options"] = "nosniff"
        headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
        headers["Content-Disposition"] = "attachment; filename*=UTF-8''" + quote(item.name, safe="")
    if item.kind == "voice":
        headers["Cache-Control"] = "private, no-store"
        headers["X-Content-Type-Options"] = "nosniff"
        headers["Content-Disposition"] = 'attachment; filename="voice.m4a"'
    if item.kind == "video" and not item.preview:
        headers["Accept-Ranges"] = "bytes"
        if header is not None:
            interval = byte_range(header, item.size)
            if interval is None:
                return Response(status_code=416, headers={"Content-Range": f"bytes */{item.size}"})
            status = 206
            headers["Content-Range"] = f"bytes {interval[0]}-{interval[1]}/{item.size}"
    try:
        body, length = await to_thread.run_sync(store.open_stream, item.key, interval)
    except Exception as exc:
        telemetry.failure("file.open", exc)
        raise AppError("storage_unavailable", 503) from None
    try:
        expected = interval[1] - interval[0] + 1 if interval else item.size
        if not (0 < length <= 5 * 1024**2 if item.preview else length == expected and length > 0):
            raise AppError("storage_unavailable", 503)
        return ObjectResponse(body, length, status, headers, mime)
    except BaseException:
        body.close()
        raise


def make_router(
    store: Objects | None,
    get_resolver: Callable[..., object],
    get_actor: Callable[..., object],
    get_viewer: Callable[..., object],
) -> APIRouter:
    router = APIRouter(tags=["media"])

    @router.get("/messages/{message_id}/attachment")
    async def attachment(
        message_id: UUID,
        variant: Literal["content", "preview"] = "content",
        range_header: Annotated[str | None, Header(alias="Range")] = None,
        actor: UUID = Depends(get_viewer),
        resolve: Resolve = Depends(get_resolver),
    ) -> Response:
        return await serve(
            store,
            await resolve(actor, "message", message_id, variant == "preview"),
            range_header,
        )

    @router.get("/chats/{chat_id}/avatar")
    async def group_avatar(
        chat_id: UUID,
        actor: UUID = Depends(get_actor),
        resolve: Resolve = Depends(get_resolver),
    ) -> Response:
        return await serve(store, await resolve(actor, "chat", chat_id, False))

    @router.get("/profiles/{account_id}/avatar")
    async def profile_avatar(
        account_id: UUID,
        actor: UUID = Depends(get_actor),
        resolve: Resolve = Depends(get_resolver),
    ) -> Response:
        return await serve(store, await resolve(actor, "account", account_id, False))

    return router

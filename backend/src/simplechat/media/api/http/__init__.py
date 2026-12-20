import asyncio
import re
from collections.abc import Callable
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Response
from pydantic import BaseModel, ConfigDict, Field

from simplechat.media.application.ports.inbound import Download, Grant, Upload
from simplechat.media.application.use_cases import MediaService
from simplechat.media.domain import ACTIVE, CATALOG, FILE_MIME, Purpose, Sticker
from simplechat.shared.errors import AppError

from .stickers import render


class StartBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chat_id: UUID | None = None
    kind: Purpose
    name: str = Field(min_length=1, max_length=255)
    mime: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9.+_-]+/[a-zA-Z0-9.+_-]+$")
    size: int = Field(strict=True, ge=1)


class AvatarBody(BaseModel):
    asset_id: UUID


class Pack(BaseModel):
    name: str
    version: int
    stickers: list[Sticker]


class Packs(BaseModel):
    items: list[Pack]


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


async def serve(service: MediaService, item: Download, header: str | None = None) -> Response:
    store = service.storage()
    status = 200
    headers = {"Cross-Origin-Resource-Policy": "same-origin"}
    interval = None
    mime = item.mime
    if item.kind == "file":
        # Old records may still carry a browser-interpretable content type.
        mime = FILE_MIME
        headers["X-Content-Type-Options"] = "nosniff"
        headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
        headers["Content-Disposition"] = "attachment; filename*=UTF-8''" + quote(item.name, safe="")
    if item.kind == "video" and not item.preview:
        headers["Accept-Ranges"] = "bytes"
        if header is not None:
            interval = byte_range(header, item.size)
            if interval is None:
                return Response(status_code=416, headers={"Content-Range": f"bytes */{item.size}"})
            status = 206
            headers["Content-Range"] = f"bytes {interval[0]}-{interval[1]}/{item.size}"
    try:
        if interval:
            data = await asyncio.to_thread(store.read, item.key, *interval)
        else:
            data = await asyncio.to_thread(
                store.get, item.key, 5 * 1024**2 if item.preview else item.size
            )
    except Exception as exc:
        raise AppError("storage_unavailable", 503) from exc
    return Response(data, status_code=status, headers=headers, media_type=mime)


Membership = Annotated[UUID | None, Header(alias="X-Membership-Id")]


def make_router(
    get_service: Callable[..., object],
    get_actor: Callable[..., object],
    get_viewer: Callable[..., object],
) -> APIRouter:
    router = APIRouter(tags=["media"])

    @router.post("/uploads", status_code=201)
    async def start(
        body: StartBody,
        mid: Membership = None,
        actor: UUID = Depends(get_actor),
        service: MediaService = Depends(get_service),
    ) -> Grant:
        return await service.start(
            actor, body.chat_id, mid, body.kind, body.name, body.mime, body.size
        )

    @router.post("/uploads/{upload_id}/complete")
    async def complete(
        upload_id: UUID,
        mid: Membership = None,
        actor: UUID = Depends(get_actor),
        service: MediaService = Depends(get_service),
    ) -> Upload:
        return await service.status(actor, upload_id, mid, complete=True)

    @router.get("/uploads/{upload_id}")
    async def status(
        upload_id: UUID,
        mid: Membership = None,
        actor: UUID = Depends(get_actor),
        service: MediaService = Depends(get_service),
    ) -> Upload:
        return await service.status(actor, upload_id, mid)

    @router.delete("/uploads/{upload_id}", status_code=204)
    async def cancel(
        upload_id: UUID,
        mid: Membership = None,
        actor: UUID = Depends(get_actor),
        service: MediaService = Depends(get_service),
    ) -> None:
        await service.cancel(actor, upload_id, mid)

    @router.get("/messages/{message_id}/attachment")
    async def attachment(
        message_id: UUID,
        variant: Literal["content", "preview"] = "content",
        range_header: Annotated[str | None, Header(alias="Range")] = None,
        actor: UUID = Depends(get_viewer),
        service: MediaService = Depends(get_service),
    ) -> Response:
        return await serve(
            service,
            await service.download(actor, message=message_id, preview=variant == "preview"),
            range_header,
        )

    @router.put("/me/avatar", status_code=204)
    async def put_profile_avatar(
        body: AvatarBody,
        actor: UUID = Depends(get_actor),
        service: MediaService = Depends(get_service),
    ) -> None:
        await service.set_avatar(actor, None, None, body.asset_id)

    @router.put("/chats/{chat_id}/avatar", status_code=204)
    async def put_group_avatar(
        chat_id: UUID,
        body: AvatarBody,
        mid: Membership = None,
        actor: UUID = Depends(get_actor),
        service: MediaService = Depends(get_service),
    ) -> None:
        await service.set_avatar(actor, chat_id, mid, body.asset_id)

    @router.get("/chats/{chat_id}/avatar")
    async def group_avatar(
        chat_id: UUID,
        actor: UUID = Depends(get_actor),
        service: MediaService = Depends(get_service),
    ) -> Response:
        return await serve(service, await service.download(actor, chat=chat_id))

    @router.get("/profiles/{account_id}/avatar")
    async def profile_avatar(
        account_id: UUID,
        actor: UUID = Depends(get_actor),
        service: MediaService = Depends(get_service),
    ) -> Response:
        return await serve(service, await service.download(actor, account=account_id))

    @router.get("/sticker-packs")
    async def packs(actor: UUID = Depends(get_actor)) -> Packs:
        return Packs(
            items=[
                Pack(
                    name="Настроение",
                    version=1,
                    stickers=[s for k, s in CATALOG.items() if k in ACTIVE],
                )
            ]
        )

    @router.get("/stickers/{sticker_id}")
    async def sticker(sticker_id: str) -> Response:
        if sticker_id not in CATALOG:
            raise AppError("sticker_not_found", 404)
        return Response(render(sticker_id), media_type="image/png")

    return router

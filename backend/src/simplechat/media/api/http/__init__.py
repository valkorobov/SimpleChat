import os
from collections.abc import Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Response
from pydantic import BaseModel, ConfigDict, Field

from simplechat.media.application.ports.inbound import Grant, Upload
from simplechat.media.application.use_cases import MediaService
from simplechat.media.domain import ACTIVE, CATALOG, Purpose, Sticker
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


Membership = Annotated[UUID | None, Header(alias="X-Membership-Id")]


def make_router(
    get_service: Callable[..., object],
    get_actor: Callable[..., object],
) -> APIRouter:
    router = APIRouter(tags=["media"])

    @router.post("/uploads", status_code=201)
    async def start(
        body: StartBody,
        mid: Membership = None,
        actor: UUID = Depends(get_actor),
        service: MediaService = Depends(get_service),
    ) -> Grant:
        if body.kind == "voice" and os.getenv("SIMPLECHAT_VOICE_MESSAGES") != "1":
            raise AppError("voice_disabled", 403)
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

    @router.put("/me/avatar", status_code=204)
    async def put_profile_avatar(
        body: AvatarBody,
        actor: UUID = Depends(get_actor),
        service: MediaService = Depends(get_service),
    ) -> None:
        await service.set_avatar(actor, None, None, body.asset_id)

    @router.delete("/me/avatar", status_code=204)
    async def delete_profile_avatar(
        actor: UUID = Depends(get_actor),
        service: MediaService = Depends(get_service),
    ) -> None:
        await service.set_avatar(actor, None, None, None)

    @router.put("/chats/{chat_id}/avatar", status_code=204)
    async def put_group_avatar(
        chat_id: UUID,
        body: AvatarBody,
        mid: Membership = None,
        actor: UUID = Depends(get_actor),
        service: MediaService = Depends(get_service),
    ) -> None:
        await service.set_avatar(actor, chat_id, mid, body.asset_id)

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

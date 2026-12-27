"""Chat resolves a resource for one request. Only File Delivery reads the bytes."""

from collections.abc import Callable
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from simplechat.bootstrap.transport import post
from simplechat.file_delivery.application import File, Resolve, Target
from simplechat.media.application.use_cases import MediaService
from simplechat.shared.errors import AppError

PATH = "/internal/files/resolve"
_file = TypeAdapter(File)


class RequestFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    actor: UUID
    target: Target
    identifier: UUID
    preview: bool


def local_resolver(media: MediaService) -> Resolve:
    async def resolve(actor: UUID, target: Target, identifier: UUID, preview: bool) -> File:
        if preview and target != "message":
            raise AppError("invalid_request", 422)
        item = await media.download(
            actor,
            message=identifier if target == "message" else None,
            chat=identifier if target == "chat" else None,
            account=identifier if target == "account" else None,
            preview=preview,
        )
        return File(item.key, item.name, item.mime, item.size, item.kind, item.preview)

    return resolve


def chat_router(get_media: Callable[..., object]) -> APIRouter:
    router = APIRouter()

    @router.post(PATH)
    async def resolve(data: RequestFile, media: MediaService = Depends(get_media)) -> File:
        return await local_resolver(media)(data.actor, data.target, data.identifier, data.preview)

    return router


async def remote_resolver() -> Resolve:
    return remote


async def remote(actor: UUID, target: Target, identifier: UUID, preview: bool) -> File:
    request = RequestFile(actor=actor, target=target, identifier=identifier, preview=preview)
    try:
        return _file.validate_python(await post("chat", PATH, request.model_dump(mode="json")))
    except ValidationError:
        raise AppError("chat_unavailable", 503) from None

from collections.abc import Callable
from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool

from simplechat.presence.application.use_cases import PresenceService


class ContactPresence(BaseModel):
    chat_id: UUID
    online: bool
    last_seen_at: datetime | None


class PresenceResponse(BaseModel):
    server_time: datetime
    items: list[ContactPresence]


def presence_router(
    get_presence: Callable[..., object], get_actor: Callable[..., object]
) -> APIRouter:
    router = APIRouter()

    @router.get("/presence", tags=["chats"])
    async def presence(
        service: PresenceService = Depends(get_presence), actor: UUID = Depends(get_actor)
    ) -> PresenceResponse:
        page = await service.visible(actor)
        return PresenceResponse(
            server_time=page.server_time,
            items=[
                ContactPresence(chat_id=chat, online=last is None, last_seen_at=last)
                for chat, last in page.by_chat.items()
            ],
        )

    return router


class Connect(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: UUID
    connection_id: UUID
    confirmed_at: AwareDatetime


class Renewal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ids: list[UUID] = Field(min_length=1, max_length=500)


class Disconnect(BaseModel):
    model_config = ConfigDict(extra="forbid")
    connection_id: UUID
    lost: StrictBool


def internal_router(get_presence: Callable[..., object]) -> APIRouter:
    router = APIRouter(prefix="/internal/presence", include_in_schema=False)

    @router.post("/connect")
    async def connect(data: Connect, service: PresenceService = Depends(get_presence)) -> bool:
        return await service.connect(data.account_id, data.connection_id, data.confirmed_at)

    @router.post("/renew")
    async def renew(data: Renewal, service: PresenceService = Depends(get_presence)) -> set[UUID]:
        return await service.renew(set(data.ids))

    @router.post("/disconnect", status_code=204)
    async def disconnect(
        data: Disconnect, service: PresenceService = Depends(get_presence)
    ) -> None:
        await service.disconnect(data.connection_id, lost=data.lost)

    return router

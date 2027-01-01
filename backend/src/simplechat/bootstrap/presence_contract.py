"""Public schema of Go Presence. Only used by the OpenAPI exporter."""

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter
from pydantic import BaseModel

from simplechat.identity.api.http.sessions import ClientHeader, SessionHeader


class ContactPresence(BaseModel):
    chat_id: UUID
    online: bool
    last_seen_at: datetime | None


class PresenceResponse(BaseModel):
    server_time: datetime
    items: list[ContactPresence]


router = APIRouter(prefix="/v1", tags=["chats"])


@router.get("/presence")
async def presence(client: ClientHeader, session: SessionHeader = None) -> PresenceResponse:
    raise NotImplementedError

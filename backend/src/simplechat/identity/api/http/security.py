from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Self
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query
from pydantic import BaseModel, ConfigDict, Field

from simplechat.identity.application.ports.inbound.security import SecurityActions
from simplechat.identity.domain.security import SecurityEvent, SecurityKind
from simplechat.identity.domain.sessions import Session

# Security event IDs cross the web and native JavaScript boundary as numbers.
MAX_EVENT_ID = 2**53 - 1


class SecurityEventResponse(BaseModel):
    id: int
    kind: SecurityKind
    created_at: datetime
    session_id: UUID | None
    device_name: str
    os: str | None
    version: str | None
    ip: str | None
    region: str | None
    count: int
    important: bool

    @classmethod
    def from_event(cls, event: SecurityEvent) -> Self:
        return cls(
            id=event.id,
            kind=event.kind,
            created_at=event.created_at,
            session_id=event.session_id,
            device_name=event.device.device_name,
            os=event.device.os,
            version=event.device.version,
            ip=event.device.ip,
            region=event.device.region,
            count=event.count,
            important=event.important,
        )


class SecurityPageResponse(BaseModel):
    items: list[SecurityEventResponse]
    next_before: int | None
    unread_count: int
    last_read_id: int


class SecurityReadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    event_id: int = Field(ge=1, le=MAX_EVENT_ID)


def make_router(get_service: Callable[..., object], current: Callable[..., object]) -> APIRouter:
    router = APIRouter(prefix="/security", tags=["security"])

    @router.get("/events")
    async def security_events(
        session: Annotated[Session, Depends(current)],
        service: Annotated[SecurityActions, Depends(get_service)],
        important: bool = False,
        before: Annotated[int | None, Query(ge=1, le=MAX_EVENT_ID)] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
    ) -> SecurityPageResponse:
        page = await service.events(session, important, before, limit)
        return SecurityPageResponse(
            items=[SecurityEventResponse.from_event(event) for event in page.items],
            next_before=page.next_before,
            unread_count=page.unread_count,
            last_read_id=page.last_read_id,
        )

    @router.get("/events/{event_id}")
    async def security_event(
        event_id: Annotated[int, Path(ge=1, le=MAX_EVENT_ID)],
        session: Annotated[Session, Depends(current)],
        service: Annotated[SecurityActions, Depends(get_service)],
    ) -> SecurityEventResponse:
        return SecurityEventResponse.from_event(await service.detail(session, event_id))

    @router.put("/read", status_code=204)
    async def mark_security_read(
        body: SecurityReadRequest,
        session: Annotated[Session, Depends(current)],
        service: Annotated[SecurityActions, Depends(get_service)],
    ) -> None:
        await service.mark_read(session, body.event_id)

    return router

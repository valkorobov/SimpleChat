from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from simplechat.messaging.application.ports.inbound import (
    MAX_EVENT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    Author,
    MessageView,
    Messaging,
    SendMessage,
)
from simplechat.messaging.domain import MAX_TEXT_LENGTH, normalize_line_endings


class SendTextBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_message_id: UUID
    kind: Literal["text"]
    text: str = Field(min_length=1, max_length=MAX_TEXT_LENGTH, strict=True)

    @field_validator("text", mode="before")
    @classmethod
    def normalize_before_length_check(cls, value: object) -> object:
        # Validate length after CRLF conversion, as in the domain.
        return normalize_line_endings(value) if isinstance(value, str) else value


class MessageResponse(BaseModel):
    message_id: UUID
    chat_id: UUID
    sender_id: UUID
    client_message_id: UUID | None = None
    kind: Literal["text"]
    text: str
    created_seq: str
    updated_seq: str
    content_version: int
    created_at: datetime
    author: Author | None = None

    @classmethod
    def from_view(cls, view: MessageView) -> "MessageResponse":
        return cls(
            message_id=view.message_id,
            chat_id=view.chat_id,
            sender_id=view.sender_id,
            client_message_id=view.client_message_id,
            kind="text",
            text=view.text,
            created_seq=str(view.created_seq),
            updated_seq=str(view.updated_seq),
            content_version=view.content_version,
            created_at=view.created_at,
            author=view.author,
        )


class HistoryResponse(BaseModel):
    membership_id: UUID
    snapshot_seq: str
    items: list[MessageResponse]
    has_more: bool


class EventResponse(BaseModel):
    seq: str
    kind: str
    entity_id: UUID


class EventPageResponse(BaseModel):
    membership_id: UUID
    events: list[EventResponse]
    messages: list[MessageResponse]
    next_after: str
    last_event_seq: str
    has_more: bool


def make_router(get_service: Callable[..., object], get_actor: Callable[..., object]) -> APIRouter:
    router = APIRouter(prefix="/chats/{chat_id}", tags=["messaging"])

    @router.post(
        "/messages",
        status_code=201,
        responses={200: {"model": MessageResponse, "description": "Already accepted"}},
        response_model_exclude_none=True,
    )
    async def send_message(
        chat_id: UUID,
        body: SendTextBody,
        response: Response,
        membership_id: Annotated[UUID, Header(alias="X-Membership-Id")],
        actor: Annotated[UUID, Depends(get_actor)],
        service: Annotated[Messaging, Depends(get_service)],
    ) -> MessageResponse:
        result = await service.send(
            SendMessage(actor, chat_id, membership_id, body.client_message_id, body.text)
        )
        if not result.created:
            response.status_code = 200
        return MessageResponse.from_view(result.message)

    @router.get("/messages", response_model_exclude_none=True)
    async def get_history(
        chat_id: UUID,
        actor: Annotated[UUID, Depends(get_actor)],
        service: Annotated[Messaging, Depends(get_service)],
        before: Annotated[str | None, Query(pattern=r"^[1-9][0-9]{0,18}$")] = None,
        limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = 50,
    ) -> HistoryResponse:
        page = await service.history(
            actor, chat_id, before=int(before) if before is not None else None, limit=limit
        )
        return HistoryResponse(
            membership_id=page.membership_id,
            snapshot_seq=str(page.snapshot_seq),
            items=[MessageResponse.from_view(item) for item in page.items],
            has_more=page.has_more,
        )

    @router.get(
        "/events",
        responses={410: {"description": "Cursor expired. Reload the chat snapshot."}},
        response_model_exclude_none=True,
    )
    async def get_events(
        chat_id: UUID,
        after: Annotated[str, Query(pattern=r"^(?:0|[1-9][0-9]{0,18})$")],
        actor: Annotated[UUID, Depends(get_actor)],
        service: Annotated[Messaging, Depends(get_service)],
        limit: Annotated[int, Query(ge=1, le=MAX_EVENT_PAGE_SIZE)] = 100,
    ) -> EventPageResponse:
        page = await service.events(actor, chat_id, after=int(after), limit=limit)
        return EventPageResponse(
            membership_id=page.membership_id,
            events=[
                EventResponse(seq=str(event.seq), kind=event.kind, entity_id=event.entity_id)
                for event in page.events
            ],
            messages=[MessageResponse.from_view(item) for item in page.messages],
            next_after=str(page.next_after),
            last_event_seq=str(page.last_event_seq),
            has_more=page.has_more,
        )

    return router

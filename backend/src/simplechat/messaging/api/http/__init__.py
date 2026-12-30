from collections.abc import Callable
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Response
from pydantic import BaseModel, ConfigDict, Field

from simplechat.messaging.application.ports.inbound import (
    MAX_EVENT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    PREVIEW_LENGTH,
    Attachment,
    Author,
    DeletedReplyTarget,
    ForwardAuthor,
    ForwardOrigin,
    MessageView,
    Messaging,
    ReplyPreview,
)
from simplechat.messaging.domain import (
    Mention,
    Reaction,
    ReadKind,
)


class OriginQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message_ids: list[UUID] = Field(min_length=1, max_length=100)


class ReplyPreviewResponse(BaseModel):
    message_id: UUID
    created_seq: str
    updated_seq: str
    sender_id: UUID
    kind: ReadKind
    text: str = Field(max_length=PREVIEW_LENGTH)
    author: Author | None = None


class DeletedReplyTargetResponse(BaseModel):
    message_id: UUID
    created_seq: str
    updated_seq: str
    deleted_at: datetime


def _reply_response(
    target: ReplyPreview | DeletedReplyTarget | None,
) -> ReplyPreviewResponse | DeletedReplyTargetResponse | None:
    if target is None:
        return None
    if isinstance(target, DeletedReplyTarget):
        return DeletedReplyTargetResponse(
            message_id=target.message_id,
            created_seq=str(target.created_seq),
            updated_seq=str(target.updated_seq),
            deleted_at=target.deleted_at,
        )
    return ReplyPreviewResponse(
        message_id=target.message_id,
        created_seq=str(target.created_seq),
        updated_seq=str(target.updated_seq),
        sender_id=target.sender_id,
        kind="file" if target.kind == "voice" else target.kind,
        text=target.text,
        author=target.author,
    )


class MessageResponse(BaseModel):
    forwarded_from: ForwardAuthor | None = None
    message_id: UUID
    chat_id: UUID
    sender_id: UUID
    client_message_id: UUID | None = None
    kind: ReadKind
    caption: str | None = None
    attachment: Attachment | None = None
    sticker_id: str | None = None
    reply_to: ReplyPreviewResponse | DeletedReplyTargetResponse | None = None
    text: str
    created_seq: str
    updated_seq: str
    content_version: int
    created_at: datetime
    author: Author | None = None
    mentions: list[Mention] = Field(default_factory=list)
    reactions: list[Reaction] = Field(default_factory=list)
    edited_at: datetime | None = None
    deleted_at: datetime | None = None
    can_edit: bool = False
    can_delete: bool = False

    @classmethod
    def from_view(cls, view: MessageView) -> "MessageResponse":
        return cls(
            message_id=view.message_id,
            chat_id=view.chat_id,
            sender_id=view.sender_id,
            client_message_id=view.client_message_id,
            kind="file" if view.kind == "voice" else view.kind,
            caption=view.text or None if view.attachment else None,
            forwarded_from=view.forwarded_from,
            attachment=view.attachment,
            sticker_id=view.sticker_id,
            reply_to=_reply_response(view.reply_to),
            text=view.text,
            created_seq=str(view.created_seq),
            updated_seq=str(view.updated_seq),
            content_version=view.content_version,
            created_at=view.created_at,
            author=view.author,
            mentions=list(view.mentions),
            reactions=list(view.reactions),
            edited_at=view.edited_at,
            deleted_at=view.deleted_at,
            can_edit=view.can_edit,
            can_delete=view.can_delete,
        )


class HistoryResponse(BaseModel):
    membership_id: UUID
    snapshot_seq: str
    items: list[MessageResponse]
    has_more: bool


class MessageContextResponse(BaseModel):
    """A bounded window around a message. Its snapshot does not advance the sync cursor."""

    membership_id: UUID
    snapshot_seq: str
    items: list[MessageResponse]
    has_before: bool
    has_after: bool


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


def read_router(get_service: Callable[..., object], get_actor: Callable[..., object]) -> APIRouter:
    router = APIRouter(prefix="/chats/{chat_id}", tags=["messaging"])

    @router.post("/forward-origins", response_model_exclude_none=True)
    async def forward_origins(
        chat_id: UUID,
        body: OriginQuery,
        response: Response,
        membership_id: Annotated[UUID, Header(alias="X-Membership-Id")],
        actor: Annotated[UUID, Depends(get_actor)],
        service: Annotated[Messaging, Depends(get_service)],
    ) -> list[ForwardOrigin]:
        response.headers["Cache-Control"] = "private, no-store"
        return await service.origins(actor, chat_id, membership_id, set(body.message_ids))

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

    @router.get("/messages/{message_id}/context", response_model_exclude_none=True)
    async def get_message_context(
        chat_id: UUID,
        message_id: UUID,
        actor: Annotated[UUID, Depends(get_actor)],
        service: Annotated[Messaging, Depends(get_service)],
    ) -> MessageContextResponse:
        page = await service.context(actor, chat_id, message_id)
        return MessageContextResponse(
            membership_id=page.membership_id,
            snapshot_seq=str(page.snapshot_seq),
            items=[MessageResponse.from_view(item) for item in page.items],
            has_before=page.has_before,
            has_after=page.has_after,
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

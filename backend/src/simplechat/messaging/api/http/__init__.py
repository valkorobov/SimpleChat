from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from simplechat.messaging.application.ports.inbound import (
    MAX_EVENT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    PREVIEW_LENGTH,
    Attachment,
    Author,
    DeletedReplyTarget,
    ForwardAuthor,
    ForwardMessage,
    ForwardOrigin,
    MessageView,
    Messaging,
    ReplyPreview,
    SendMessage,
    VersionConflict,
)
from simplechat.messaging.domain import (
    MAX_TEXT_LENGTH,
    Mention,
    Reaction,
    ReadKind,
    normalize_line_endings,
)


class SendForwardBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["forward"]
    client_message_id: UUID
    source_chat_id: UUID
    source_membership_id: UUID
    source_message_id: UUID
    source_content_version: int = Field(gt=0, strict=True)


class ForwardPending(BaseModel):
    status: Literal["preparing"] = "preparing"
    retry_after_ms: int = 1200


class OriginQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message_ids: list[UUID] = Field(min_length=1, max_length=100)


class SendTextBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_message_id: UUID
    kind: Literal["text"]
    reply_to_message_id: UUID | None = None
    mentions: list[Mention] = Field(default_factory=list, max_length=820)
    text: str = Field(min_length=1, max_length=MAX_TEXT_LENGTH, strict=True)

    @field_validator("text", mode="before")
    @classmethod
    def normalize_before_length_check(cls, value: object) -> object:
        # Validate length after CRLF conversion, as in the domain.
        return normalize_line_endings(value) if isinstance(value, str) else value


class SendMediaBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_message_id: UUID
    kind: Literal["photo", "video", "file"]
    reply_to_message_id: UUID | None = None
    asset_id: UUID
    caption: str | None = Field(default=None, max_length=2048)


class SendVoiceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_message_id: UUID
    kind: Literal["voice"]
    reply_to_message_id: UUID | None = None
    asset_id: UUID


class SendStickerBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_message_id: UUID
    kind: Literal["sticker"]
    reply_to_message_id: UUID | None = None
    sticker_id: str = Field(max_length=40, pattern=r"^[a-z0-9_-]+$")


class EditCaptionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1, strict=True)
    caption: str | None = Field(max_length=2048)


class EditBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1, strict=True)
    text: str = Field(max_length=8192, strict=True)
    mentions: list[Mention] = Field(default_factory=list, max_length=820)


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


def make_router(
    get_service: Callable[..., object],
    get_actor: Callable[..., object],
    *,
    admit_send: Callable[..., object] | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/chats/{chat_id}", tags=["messaging"])

    @router.post(
        "/messages",
        status_code=201,
        dependencies=[Depends(admit_send)] if admit_send else [],
        response_model=MessageResponse,
        responses={
            202: {"model": ForwardPending},
            200: {"model": MessageResponse, "description": "Already accepted"},
        },
        response_model_exclude_none=True,
    )
    async def send_message(
        chat_id: UUID,
        body: Annotated[
            SendTextBody | SendMediaBody | SendVoiceBody | SendStickerBody | SendForwardBody,
            Field(discriminator="kind"),
        ],
        response: Response,
        membership_id: Annotated[UUID, Header(alias="X-Membership-Id")],
        actor: Annotated[UUID, Depends(get_actor)],
        service: Annotated[Messaging, Depends(get_service)],
    ) -> MessageResponse | JSONResponse:
        if isinstance(body, SendForwardBody):
            forwarded = await service.forward(
                ForwardMessage(
                    actor,
                    chat_id,
                    membership_id,
                    body.client_message_id,
                    body.source_chat_id,
                    body.source_membership_id,
                    body.source_message_id,
                    body.source_content_version,
                )
            )
            if forwarded is None:
                return JSONResponse(status_code=202, content=ForwardPending().model_dump())
            response.status_code = 201 if forwarded.created else 200
            return MessageResponse.from_view(forwarded.message)
        result = await service.send(
            SendMessage(
                actor,
                chat_id,
                membership_id,
                body.client_message_id,
                body.text
                if isinstance(body, SendTextBody)
                else (body.caption or "")
                if isinstance(body, SendMediaBody)
                else "",
                tuple(body.mentions) if isinstance(body, SendTextBody) else (),
                kind=body.kind,
                asset_id=body.asset_id
                if isinstance(body, (SendMediaBody, SendVoiceBody))
                else None,
                sticker_id=body.sticker_id if isinstance(body, SendStickerBody) else None,
                reply_to_message_id=body.reply_to_message_id,
            )
        )
        if not result.created:
            response.status_code = 200
        return MessageResponse.from_view(result.message)

    return router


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


class EditConflict(BaseModel):
    code: Literal["version_conflict"] = "version_conflict"
    current: MessageResponse


Membership = Annotated[UUID, Header(alias="X-Membership-Id")]


def actions_router(
    get_service: Callable[..., object], get_actor: Callable[..., object]
) -> APIRouter:
    router = APIRouter(prefix="/messages/{message_id}", tags=["messaging"])

    @router.patch(
        "",
        response_model=MessageResponse,
        response_model_exclude_none=True,
        responses={409: {"model": EditConflict}},
    )
    async def edit(
        message_id: UUID,
        body: EditBody | EditCaptionBody,
        mid: Membership,
        actor: UUID = Depends(get_actor),
        service: Messaging = Depends(get_service),
    ) -> MessageResponse | JSONResponse:
        try:
            message = await service.edit(
                actor,
                mid,
                message_id,
                body.expected_version,
                body.text if isinstance(body, EditBody) else body.caption or "",
                tuple(body.mentions) if isinstance(body, EditBody) else (),
                is_caption=isinstance(body, EditCaptionBody),
            )
        except VersionConflict as error:
            conflict = EditConflict(current=MessageResponse.from_view(error.current))
            return JSONResponse(
                conflict.model_dump(mode="json", exclude_none=True), status_code=409
            )
        return MessageResponse.from_view(message)

    @router.delete("", response_model_exclude_none=True)
    async def remove(
        message_id: UUID,
        mid: Membership,
        actor: UUID = Depends(get_actor),
        service: Messaging = Depends(get_service),
    ) -> MessageResponse:
        return MessageResponse.from_view(await service.delete(actor, mid, message_id))

    @router.put("/reactions/{emoji_id}", response_model_exclude_none=True)
    async def put_reaction(
        message_id: UUID,
        emoji_id: str,
        mid: Membership,
        actor: UUID = Depends(get_actor),
        service: Messaging = Depends(get_service),
    ) -> MessageResponse:
        return MessageResponse.from_view(
            await service.react(actor, mid, message_id, emoji_id, True)
        )

    @router.delete("/reactions/{emoji_id}", response_model_exclude_none=True)
    async def remove_reaction(
        message_id: UUID,
        emoji_id: str,
        mid: Membership,
        actor: UUID = Depends(get_actor),
        service: Messaging = Depends(get_service),
    ) -> MessageResponse:
        return MessageResponse.from_view(
            await service.react(actor, mid, message_id, emoji_id, False)
        )

    return router

import os
from collections.abc import Callable
from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from simplechat.conversations.application.ports.inbound import (
    ChatItem,
    ChatListReader,
    ConversationActions,
    SystemEventKind,
)
from simplechat.conversations.domain import Role
from simplechat.shared.errors import AppError


class OpenSavedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OpenDirectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: UUID


class MarkReadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    membership_id: UUID
    last_read_seq: str = Field(pattern=r"^[1-9][0-9]{0,18}$")


class ReadResponse(BaseModel):
    membership_id: UUID
    last_read_seq: str
    unread_count: int
    last_event_seq: str


class PeerResponse(BaseModel):
    account_id: UUID
    username: str
    display_name: str


class LastMessageResponse(BaseModel):
    message_id: UUID
    sender_id: UUID
    text: str
    created_at: datetime
    created_seq: str
    author: PeerResponse | None = None
    deleted_at: datetime | None = None


class ReadReceiptResponse(BaseModel):
    """Only for the caller's outgoing messages with after_seq < created_seq <= through_seq."""

    after_seq: str
    through_seq: str


class ChatResponse(BaseModel):
    kind: Literal["direct", "group", "saved"]
    chat_id: UUID
    membership_id: UUID
    peer: PeerResponse | None
    title: str
    description: str | None
    members_count: int
    role: Role
    pinned_at: datetime | None
    archived: bool
    hidden: bool
    muted: bool
    blocked_by_me: bool
    blocked: bool
    avatar_id: UUID | None = None
    created_at: datetime
    last_event_seq: str
    last_read_seq: str
    read_receipts: list[ReadReceiptResponse] = Field(default_factory=list)
    last_message: LastMessageResponse | None
    unread_count: int

    @classmethod
    def from_item(cls, item: ChatItem) -> Self:
        message = item.last_message
        preview = None
        if message is not None:
            preview = LastMessageResponse(
                message_id=message.message_id,
                sender_id=message.sender_id,
                text=message.text,
                created_at=message.created_at,
                created_seq=str(message.created_seq),
                deleted_at=message.deleted_at,
                author=PeerResponse.model_validate(message.author, from_attributes=True)
                if message.author
                else None,
            )
        return cls(
            kind="saved" if item.saved else "direct" if item.peer else "group",
            title=item.title,
            description=item.description,
            members_count=item.members_count,
            role=item.role,
            pinned_at=item.pinned_at,
            archived=item.archived,
            hidden=item.hidden,
            muted=item.muted,
            blocked_by_me=item.blocked_by_me,
            blocked=item.blocked,
            avatar_id=item.avatar_id,
            chat_id=item.chat_id,
            membership_id=item.membership_id,
            peer=PeerResponse(
                account_id=item.peer.account_id,
                username=item.peer.username,
                display_name=item.peer.display_name,
            )
            if item.peer
            else None,
            created_at=item.created_at,
            last_event_seq=str(item.last_event_seq),
            last_read_seq=str(item.last_read_seq),
            read_receipts=[
                ReadReceiptResponse(
                    after_seq=str(span.after_seq), through_seq=str(span.through_seq)
                )
                for span in item.read_receipts
            ],
            last_message=preview,
            unread_count=item.unread_count,
        )


class SecurityLastEventResponse(BaseModel):
    id: int
    kind: SystemEventKind
    created_at: datetime
    count: int


class SecurityChatPreviewResponse(BaseModel):
    kind: Literal["system"]
    key: Literal["security"]
    last_event: SecurityLastEventResponse
    unread_count: int


class ChatCapabilities(BaseModel):
    replies: bool
    saved_messages: bool | None = Field(default=None, exclude_if=lambda enabled: not enabled)
    forwarding: bool | None = Field(default=None, exclude_if=lambda enabled: not enabled)
    voice_transcription: bool | None = Field(default=None, exclude_if=lambda enabled: not enabled)
    local_voice_transcription: bool | None = Field(
        default=None, exclude_if=lambda enabled: not enabled
    )
    voice_messages: bool | None = Field(default=None, exclude_if=lambda enabled: not enabled)


class ChatListResponse(BaseModel):
    items: list[ChatResponse]
    system: SecurityChatPreviewResponse | None = None
    own_avatar_id: UUID | None = None
    capabilities: ChatCapabilities | None = None


def make_router(
    get_service: Callable[..., object],
    get_actor: Callable[..., object],
    *,
    include_list: bool = False,
) -> APIRouter:
    router = APIRouter(prefix="/chats", tags=["chats"])

    @router.post("/saved", responses={201: {"model": ChatResponse}})
    async def open_saved(
        request: Request,
        response: Response,
        body: OpenSavedRequest | None = None,
        actor: UUID = Depends(get_actor),
        service: ConversationActions = Depends(get_service),
    ) -> ChatResponse:
        if request.query_params:
            raise AppError("invalid_request", 422)
        item, created = await service.open_saved(actor)
        response.status_code = 201 if created else 200
        return ChatResponse.from_item(item)

    @router.post("/direct")
    async def open_direct(
        body: OpenDirectRequest,
        service: ConversationActions = Depends(get_service),
        actor: UUID = Depends(get_actor),
    ) -> ChatResponse:
        return ChatResponse.from_item(await service.open_direct(actor, body.account_id))

    @router.put("/{chat_id}/read")
    async def mark_read(
        chat_id: UUID,
        body: MarkReadRequest,
        service: ConversationActions = Depends(get_service),
        actor: UUID = Depends(get_actor),
    ) -> ReadResponse:
        state = await service.mark_read(actor, chat_id, body.membership_id, int(body.last_read_seq))
        return ReadResponse(
            membership_id=state.membership_id,
            last_read_seq=str(state.last_read_seq),
            unread_count=state.unread_count,
            last_event_seq=str(state.last_event_seq),
        )

    if include_list:
        add_list_route(router, get_service, get_actor)
    return router


def add_list_route(
    router: APIRouter, get_service: Callable[..., object], get_actor: Callable[..., object]
) -> None:
    @router.get("")
    async def list_chats(
        include_saved: bool = False,
        service: ChatListReader = Depends(get_service),
        actor: UUID = Depends(get_actor),
    ) -> ChatListResponse:
        page = await service.chat_list(actor)
        system = None
        if event := page.system:
            system = SecurityChatPreviewResponse(
                kind="system",
                key="security",
                last_event=SecurityLastEventResponse(
                    id=event.event_id,
                    kind=event.event_kind,
                    created_at=event.created_at,
                    count=event.count,
                ),
                unread_count=event.unread_count,
            )
        return ChatListResponse(
            items=[
                ChatResponse.from_item(item)
                for item in page.items
                if include_saved or not item.saved
            ],
            system=system,
            own_avatar_id=page.own_avatar_id,
            capabilities=ChatCapabilities(
                replies=True,
                saved_messages=include_saved and os.getenv("SIMPLECHAT_SAVED_MESSAGES") == "1",
                forwarding=os.getenv("SIMPLECHAT_FORWARDING") == "1",
                voice_transcription=os.getenv("SIMPLECHAT_VOICE_TRANSCRIPTION") == "1",
                local_voice_transcription=os.getenv("SIMPLECHAT_LOCAL_TRANSCRIPTION") == "1",
                voice_messages=os.getenv("SIMPLECHAT_VOICE_MESSAGES") == "1",
            ),
        )

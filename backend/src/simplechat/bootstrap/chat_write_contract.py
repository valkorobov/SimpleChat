"""OpenAPI declarations for the Go service. Never mounted on a Python app."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Header
from pydantic import BaseModel, ConfigDict, Field

from simplechat.identity.api.http.sessions import ClientHeader, SessionHeader
from simplechat.messaging.api.http import MessageResponse
from simplechat.messaging.domain import MAX_TEXT_LENGTH, Mention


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


class SendTextBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_message_id: UUID
    kind: Literal["text"]
    reply_to_message_id: UUID | None = None
    mentions: list[Mention] = Field(default_factory=list, max_length=820)
    text: str = Field(min_length=1, max_length=MAX_TEXT_LENGTH, strict=True)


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


class EditConflict(BaseModel):
    code: Literal["version_conflict"] = "version_conflict"
    current: MessageResponse


Membership = Annotated[UUID, Header(alias="X-Membership-Id")]


router = APIRouter(prefix="/v1", tags=["messaging"])


@router.post(
    "/chats/{chat_id}/messages",
    status_code=201,
    responses={
        202: {"model": ForwardPending},
        200: {"model": MessageResponse, "description": "Already accepted"},
    },
)
def send_message(
    chat_id: UUID,
    body: Annotated[
        SendTextBody | SendMediaBody | SendVoiceBody | SendStickerBody | SendForwardBody,
        Field(discriminator="kind"),
    ],
    membership_id: Membership,
    client: ClientHeader,
    session: SessionHeader = None,
) -> MessageResponse:
    raise NotImplementedError


@router.patch("/messages/{message_id}", responses={409: {"model": EditConflict}})
def edit(
    message_id: UUID,
    body: EditBody | EditCaptionBody,
    mid: Membership,
    client: ClientHeader,
    session: SessionHeader = None,
) -> MessageResponse:
    raise NotImplementedError


@router.delete("/messages/{message_id}")
def remove(
    message_id: UUID, mid: Membership, client: ClientHeader, session: SessionHeader = None
) -> MessageResponse:
    raise NotImplementedError


@router.put("/messages/{message_id}/reactions/{emoji_id}")
def put_reaction(
    message_id: UUID,
    emoji_id: str,
    mid: Membership,
    client: ClientHeader,
    session: SessionHeader = None,
) -> MessageResponse:
    raise NotImplementedError


@router.delete("/messages/{message_id}/reactions/{emoji_id}")
def remove_reaction(
    message_id: UUID,
    emoji_id: str,
    mid: Membership,
    client: ClientHeader,
    session: SessionHeader = None,
) -> MessageResponse:
    raise NotImplementedError

"""HTTP request and response schemas for calls."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from simplechat.calls.domain import Media


class CallEndpoint(BaseModel):
    model_config = ConfigDict(extra="forbid")
    endpoint_id: UUID = Field(repr=False)


class CallCommand(CallEndpoint):
    request_id: UUID


class CreateCall(CallCommand):
    chat_id: UUID
    membership_id: UUID
    requested_media: Media = "audio"


class WebPushClaim(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: UUID
    call_id: UUID
    session_id: UUID
    binding_id: UUID
    detailed: bool = Field(strict=True)
    retry_token: UUID | None = Field(default=None, repr=False)


class WebPushGrant(BaseModel):
    job_id: UUID
    retry_token: UUID = Field(repr=False)
    caller_name: str | None = Field(repr=False)
    expires_at: datetime
    requested_media: Media


class IceServer(BaseModel):
    urls: list[str]
    username: str | None = None
    credential: str | None = Field(default=None, repr=False)


class CallTicket(BaseModel):
    ticket: str = Field(repr=False)
    ice_servers: list[IceServer]
    relay_only: bool
    video_enabled: bool

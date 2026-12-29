"""Wire format for multi-party calls. Never include a link or ticket in a room snapshot."""

import unicodedata
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from simplechat.calls.domain.groups import Access, Media

type Code = Annotated[str, Field(pattern="^[0-9a-f]{64}$", max_length=64)]
type Action = Literal[
    "snapshot",
    "start",
    "join",
    "leave",
    "end",
    "approve",
    "reject",
    "kick",
    "mute",
    "transfer",
    "lock",
    "link",
    "revoke",
    "invite",
    "screen",
    "watch",
    "allow",
]


class GroupOptions(BaseModel):
    enabled: bool
    video: bool
    guests: bool
    external: bool
    screen: bool
    invites: bool
    limit: int
    call_activities: bool = Field(default_factory=lambda: False)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateMeeting(Strict):
    chat_id: UUID | None = None
    membership_id: UUID | None = None
    access: Access
    approval: bool = True
    media: Media = "audio"
    request_id: UUID


class GroupLink(Strict):
    code: Code


class GroupGuest(GroupLink):
    name: str = Field(min_length=1, max_length=48)

    @field_validator("name")
    @classmethod
    def clean(cls, v: str) -> str:
        name = " ".join(v.split())
        if not name or any(unicodedata.category(c).startswith("C") for c in name):
            raise ValueError("invalid guest name")
        return name


class GuestKey(BaseModel):
    guest_token: str


class GroupPreview(BaseModel):
    id: UUID
    access: Access
    media: Media
    approval: bool
    state: Literal["pending", "active"]


class GroupCommand(Strict):
    code: Code | None = None
    endpoint_id: UUID | None = None
    target: UUID | None = None
    account_id: UUID | None = None
    enabled: bool | None = None
    request_id: UUID | None = None
    revision: int | None = None
    expected_approved_seat_id: UUID | None = None


class GroupPerson(BaseModel):
    id: UUID
    name: str
    guest: bool
    host: bool


class GroupView(GroupPreview):
    chat_id: UUID | None
    started_at: datetime | None
    locked: bool
    has_link: bool
    limit: int
    count: int
    host: bool
    self_id: UUID | None
    admission_expires_at: datetime | None = None
    status: Literal["outside", "waiting", "approved", "connected", "rejected"]
    participants: list[GroupPerson]
    waiting: list[GroupPerson]
    screen_id: UUID | None
    viewers: list[UUID]
    requests: list[UUID]
    revision: int


class GroupTicket(BaseModel):
    url: str
    token: str


class GroupResult(BaseModel):
    room: GroupView | None
    code: Code | None = None
    rtc: GroupTicket | None = None

"""Public schema of Go Notifications. Only used by the OpenAPI exporter."""

from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Header
from pydantic import BaseModel, ConfigDict, Field
from pydantic.json_schema import SkipJsonSchema

from simplechat.identity.api.http.sessions import ClientHeader, SessionHeader


class DevicePreview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: int = Field(ge=1, le=1)


class HiddenPreview(DevicePreview):
    mode: Literal["hidden"]


class FullPreview(DevicePreview):
    mode: Literal["full"]
    public_key: str = Field(
        min_length=88,
        max_length=88,
        description="Standard base64 of the uncompressed X9.63 P-256 public key.",
    )


class DeviceRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    token: str = Field(pattern=r"^(?:[a-fA-F0-9]{2}){16,256}$", repr=False)
    preview: FullPreview | HiddenPreview | None = Field(default=None, discriminator="mode")


class CallActivityRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    room_id: UUID
    endpoint_id: UUID
    seat_id: UUID
    version: int = Field(strict=True, gt=0, le=9_007_199_254_740_991)
    token: str = Field(strict=True, pattern=r"^(?:[a-fA-F0-9]{2}){16,256}$", repr=False)


class VoIPRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    token: str | None = Field(
        default=None,
        pattern=r"^(?:[a-fA-F0-9]{2}){16,256}$",
        repr=False,
        description="Hex PushKit token. Omit while pending to preserve this device's registration. Null disables push.",
    )
    device_secret: str = Field(pattern=r"^[a-f0-9]{64}$", repr=False)


class WebSubscriptionKeys(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    p256dh: str = Field(pattern=r"^[a-zA-Z0-9_-]{87}$", repr=False)
    auth: str = Field(pattern=r"^[a-zA-Z0-9_-]{22}$", repr=False)


type WebMode = Literal["hidden", "full"]


@dataclass(frozen=True, slots=True)
class WebEvents:
    message: bool
    membership: bool
    security: bool
    incoming_call: bool


@dataclass(frozen=True, slots=True)
class WebBinding:
    binding_id: str
    key_id: str
    mode: WebMode
    events: WebEvents


@dataclass(frozen=True, slots=True)
class VapidKey:
    key_id: str
    public_key: str


@dataclass(frozen=True, slots=True)
class WebPushStatus:
    available: bool
    revision: str
    vapid: VapidKey | None
    binding: WebBinding | None
    supports_events: Literal[True]
    incoming_call_available: bool


class BrowserSubscription(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    endpoint: str = Field(min_length=1, max_length=2048, repr=False)
    keys: WebSubscriptionKeys = Field(repr=False)


class WebPushRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    subscription: BrowserSubscription = Field(repr=False)
    key_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    mode: WebMode
    events: WebEvents | SkipJsonSchema[None] = Field(default_factory=lambda: None)


Revision = Annotated[str, Header(alias="X-Binding-Revision", min_length=1, max_length=64)]
router = APIRouter(prefix="/v1/notifications", tags=["notifications"])


@router.get("/web")
async def web_status(client: ClientHeader, session: SessionHeader = None) -> WebPushStatus:
    raise NotImplementedError


@router.put("/web")
async def register_web(
    body: WebPushRegistration,
    client: ClientHeader,
    session: SessionHeader = None,
    *,
    revision: Revision,
) -> WebPushStatus:
    raise NotImplementedError


@router.delete("/web", status_code=204)
async def remove_web(
    client: ClientHeader, session: SessionHeader = None, *, revision: Revision
) -> None:
    raise NotImplementedError


@router.put("/device", status_code=204)
async def register_device(
    body: DeviceRegistration, client: ClientHeader, session: SessionHeader = None
) -> None:
    raise NotImplementedError


@router.delete("/device", status_code=204)
async def remove_device(client: ClientHeader, session: SessionHeader = None) -> None:
    raise NotImplementedError


@router.put("/voip-device", status_code=204)
async def register_voip_device(
    body: VoIPRegistration, client: ClientHeader, session: SessionHeader = None
) -> None:
    raise NotImplementedError


@router.delete("/voip-device", status_code=204)
async def remove_voip_device(client: ClientHeader, session: SessionHeader = None) -> None:
    raise NotImplementedError


@router.put("/call-activities/{binding_id}", status_code=204)
async def register_call_activity(
    binding_id: UUID,
    body: CallActivityRegistration,
    client: ClientHeader,
    session: SessionHeader = None,
) -> None:
    raise NotImplementedError


@router.delete("/call-activities/{binding_id}", status_code=204)
async def remove_call_activity(
    binding_id: UUID, client: ClientHeader, session: SessionHeader = None
) -> None:
    raise NotImplementedError

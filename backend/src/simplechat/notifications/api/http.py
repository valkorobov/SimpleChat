import base64
from collections.abc import Callable
from typing import Annotated, Literal
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import APIRouter, Depends, Header, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic.json_schema import SkipJsonSchema

from simplechat.notifications.application.use_cases import (
    NotificationService,
    PreviewSettings,
    Principal,
    WebMode,
    WebPushStatus,
    WebSettings,
)
from simplechat.notifications.application.web import WebEvents, WebSubscription
from simplechat.shared.errors import AppError


class DevicePreview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: int = Field(ge=1, le=1)


class HiddenPreview(DevicePreview):
    mode: Literal["hidden"]


class FullPreview(DevicePreview):
    mode: Literal["full"]
    public_key: bytes = Field(
        repr=False, description="Standard base64 of the uncompressed X9.63 P-256 public key."
    )

    @field_validator(
        "public_key",
        mode="before",
        json_schema_input_type=Annotated[str, Field(min_length=88, max_length=88)],
    )
    @classmethod
    def decode_key(cls, value: object) -> bytes:
        if not isinstance(value, str) or len(value) != 88:
            raise ValueError("Invalid preview key")
        key = base64.b64decode(value, validate=True)
        if len(key) != 65 or base64.b64encode(key).decode("ascii") != value:
            raise ValueError("Invalid preview key")
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), key)
        return key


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

    @field_validator("p256dh")
    @classmethod
    def check_point(cls, value: str) -> str:
        key = base64.urlsafe_b64decode(value + "=")
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), key)
        return value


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

    @field_validator("events", mode="before")
    @classmethod
    def check_events(cls, value: object) -> WebEvents:
        # A legacy client omits the whole selection. Never infer consent from
        # missing categories, unexpected keys, integers or strings in a new PUT.
        if (
            not isinstance(value, dict)
            or value.keys() != {"message", "membership", "security", "incoming_call"}
            or not all(isinstance(item, bool) for item in value.values())
            or not any(value.values())
        ):
            raise ValueError("Invalid event selection")
        return WebEvents(**value)

    def settings(self) -> WebSettings:
        data = self.subscription
        subscription = WebSubscription(data.endpoint, data.keys.p256dh, data.keys.auth)
        try:
            subscription.validate()
        except ValueError:
            raise AppError("invalid_request", 422) from None
        return WebSettings(subscription, self.key_id, self.mode, self.events)


def binding_revision(
    request: Request,
    revision: Annotated[str, Header(alias="X-Binding-Revision", min_length=1, max_length=64)],
) -> str:
    if len(request.headers.getlist("X-Binding-Revision")) != 1:
        raise AppError("invalid_request", 422)
    return revision


def make_router(
    get_service: Callable[..., object],
    passive: Callable[..., object],
) -> APIRouter:
    router = APIRouter(prefix="/notifications", tags=["notifications"])

    @router.get("/web")
    async def web_status(
        principal: Annotated[Principal, Depends(passive)],
        service: Annotated[NotificationService, Depends(get_service)],
    ) -> WebPushStatus:
        return await service.web_status(principal)

    @router.put("/web")
    async def register_web(
        body: WebPushRegistration,
        principal: Annotated[Principal, Depends(passive)],
        revision: Annotated[str, Depends(binding_revision)],
        service: Annotated[NotificationService, Depends(get_service)],
    ) -> WebPushStatus:
        return await service.bind_web(principal, revision, body.settings())

    @router.delete("/web", status_code=204)
    async def remove_web(
        principal: Annotated[Principal, Depends(passive)],
        revision: Annotated[str, Depends(binding_revision)],
        service: Annotated[NotificationService, Depends(get_service)],
    ) -> None:
        await service.bind_web(principal, revision, None)

    @router.put("/device", status_code=204)
    async def register_device(
        body: DeviceRegistration,
        principal: Annotated[Principal, Depends(passive)],
        service: Annotated[NotificationService, Depends(get_service)],
    ) -> None:
        options = body.preview
        preview = (
            PreviewSettings(
                options.version, options.public_key if isinstance(options, FullPreview) else None
            )
            if options is not None
            else None
        )
        await service.bind(principal, body.token, preview)

    @router.delete("/device", status_code=204)
    async def remove_device(
        principal: Annotated[Principal, Depends(passive)],
        service: Annotated[NotificationService, Depends(get_service)],
    ) -> None:
        await service.bind(principal, None)

    @router.put("/voip-device", status_code=204)
    async def register_voip_device(
        body: VoIPRegistration,
        principal: Annotated[Principal, Depends(passive)],
        service: Annotated[NotificationService, Depends(get_service)],
    ) -> None:
        await service.bind_voip(
            principal,
            body.token,
            body.device_secret,
            token_pending="token" not in body.model_fields_set,
        )

    @router.delete("/voip-device", status_code=204)
    async def remove_voip_device(
        principal: Annotated[Principal, Depends(passive)],
        service: Annotated[NotificationService, Depends(get_service)],
    ) -> None:
        await service.bind_voip(principal, None, None)

    return router

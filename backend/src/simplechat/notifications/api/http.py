import base64
from collections.abc import Callable
from typing import Annotated, Literal

from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, field_validator

from simplechat.notifications.application.use_cases import (
    NotificationService,
    PreviewSettings,
    Principal,
)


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


class VoIPRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    token: str | None = Field(
        default=None,
        pattern=r"^(?:[a-fA-F0-9]{2}){16,256}$",
        repr=False,
        description="Hex PushKit token. Omit while pending to preserve this device's registration. Null disables push.",
    )
    device_secret: str = Field(pattern=r"^[a-f0-9]{64}$", repr=False)


def make_router(get_service: Callable[..., object], current: Callable[..., object]) -> APIRouter:
    router = APIRouter(prefix="/notifications", tags=["notifications"])

    @router.put("/device", status_code=204)
    async def register_device(
        body: DeviceRegistration,
        principal: Annotated[Principal, Depends(current)],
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
        principal: Annotated[Principal, Depends(current)],
        service: Annotated[NotificationService, Depends(get_service)],
    ) -> None:
        await service.bind(principal, None)

    @router.put("/voip-device", status_code=204)
    async def register_voip_device(
        body: VoIPRegistration,
        principal: Annotated[Principal, Depends(current)],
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
        principal: Annotated[Principal, Depends(current)],
        service: Annotated[NotificationService, Depends(get_service)],
    ) -> None:
        await service.bind_voip(principal, None, None)

    return router

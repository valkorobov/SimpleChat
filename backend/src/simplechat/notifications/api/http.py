from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from simplechat.notifications.application.use_cases import NotificationService, Principal


class DeviceRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    token: str = Field(pattern=r"^(?:[a-fA-F0-9]{2}){16,256}$", repr=False)


def make_router(get_service: Callable[..., object], current: Callable[..., object]) -> APIRouter:
    router = APIRouter(prefix="/notifications", tags=["notifications"])

    @router.put("/device", status_code=204)
    async def register_device(
        body: DeviceRegistration,
        principal: Annotated[Principal, Depends(current)],
        service: Annotated[NotificationService, Depends(get_service)],
    ) -> None:
        await service.bind(principal, body.token)

    @router.delete("/device", status_code=204)
    async def remove_device(
        principal: Annotated[Principal, Depends(current)],
        service: Annotated[NotificationService, Depends(get_service)],
    ) -> None:
        await service.bind(principal, None)

    return router

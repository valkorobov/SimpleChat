from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.json_schema import SkipJsonSchema

from simplechat.identity.application.ports.inbound import (
    OwnProfile,
    ProfileConflict,
    ProfileEditor,
    PublicProfile,
    UsernameCooldown,
)
from simplechat.identity.domain.sessions import Session


class ProfileUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_version: int = Field(ge=1, le=2**53 - 1)
    display_name: str | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    username: str | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    bio: str | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def separate_username(self) -> Self:
        fields = self.model_fields_set - {"expected_version"}
        if not fields or ("display_name" in fields and self.display_name is None):
            raise ValueError("Missing profile field")
        if "username" in fields and (fields != {"username"} or self.username is None):
            raise ValueError("Change username separately")
        return self


class ProfileVersionError(BaseModel):
    code: Literal["profile_conflict"]
    profile: OwnProfile


class UsernameCooldownError(BaseModel):
    code: Literal["username_cooldown"]
    username_change_available_at: datetime


class UsernameTakenError(BaseModel):
    code: Literal["username_taken"]


def editor_router(
    get_service: Callable[..., object],
    get_actor: Callable[..., object],
    passive: Callable[..., object],
) -> APIRouter:
    router = APIRouter(tags=["identity"])

    @router.get("/me/profile")
    async def own_profile(
        session: Annotated[Session, Depends(passive)],
        service: Annotated[ProfileEditor, Depends(get_service)],
    ) -> OwnProfile:
        return await service.own_profile(session.account_id)

    @router.get("/profiles/{account_id}")
    async def public_profile(
        account_id: UUID,
        _session: Annotated[Session, Depends(passive)],
        service: Annotated[ProfileEditor, Depends(get_service)],
    ) -> PublicProfile:
        return await service.public_profile(account_id)

    @router.patch(
        "/me/profile",
        response_model=OwnProfile,
        responses={
            409: {"model": ProfileVersionError | UsernameCooldownError | UsernameTakenError}
        },
    )
    async def edit_profile(
        body: ProfileUpdate,
        actor: Annotated[UUID, Depends(get_actor)],
        service: Annotated[ProfileEditor, Depends(get_service)],
    ) -> OwnProfile | JSONResponse:
        try:
            return await service.edit_profile(
                actor,
                body.expected_version,
                display_name=body.display_name,
                username=body.username,
                bio=body.bio,
                set_bio="bio" in body.model_fields_set,
            )
        except ProfileConflict as exc:
            conflict = ProfileVersionError(code="profile_conflict", profile=exc.profile)
            return JSONResponse(conflict.model_dump(mode="json"), status_code=409)
        except UsernameCooldown as exc:
            cooldown = UsernameCooldownError(
                code="username_cooldown", username_change_available_at=exc.available_at
            )
            return JSONResponse(cooldown.model_dump(mode="json"), status_code=409)

    return router

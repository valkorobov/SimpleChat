"""Identity's private HTTP contract and Chat's local public directory."""

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID

from fastapi import APIRouter, Body, Depends
from pydantic import BaseModel, Field, RootModel, TypeAdapter, ValidationError
from sqlalchemy import DateTime, String, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from simplechat.bootstrap.transport import Event, post
from simplechat.identity.application.ports.inbound import Profile
from simplechat.identity.application.ports.inbound.security import SecurityPreview
from simplechat.identity.domain.sessions import Client, DeviceInfo, Session
from simplechat.shared.database import Base
from simplechat.shared.errors import AppError

if TYPE_CHECKING:
    from simplechat.bootstrap.services import Services


class Preview(RootModel[SecurityPreview | None]):
    pass


class Resolve(BaseModel):
    access_token: str = Field(repr=False)
    client: Client
    activity: bool
    expected_id: UUID | None
    ip: str | None


def router(graph: Callable[..., object]) -> APIRouter:
    api = APIRouter(prefix="/internal")

    @api.post("/resolve")
    async def resolve(data: Resolve, services: "Services" = Depends(graph)) -> Session:
        session = await services.sessions.resolve(**data.model_dump())
        return replace(session, device=DeviceInfo("Unknown", None, None, None))

    @api.post("/security-preview")
    async def preview(
        account_id: UUID = Body(embed=True), services: "Services" = Depends(graph)
    ) -> Preview:
        return Preview(root=await services.security.preview(account_id))

    @api.post("/profiles")
    async def profiles(
        ids: set[UUID] = Body(embed=True), services: "Services" = Depends(graph)
    ) -> list[Profile]:
        async with services.uow.transaction(snapshot=True):
            return list((await services.accounts.profiles(ids)).values())

    return api


async def _fetch[T](path: str, data: dict[str, object], response: TypeAdapter[T]) -> T:
    try:
        return response.validate_python(await post("identity", "/internal/" + path, data))
    except ValidationError:
        raise AppError("service_unavailable", 503) from None


_session = TypeAdapter(Session)
_preview = TypeAdapter(Preview)
_profiles = TypeAdapter(list[Profile])


class RemoteSessions:
    async def resolve(
        self,
        access_token: str,
        client: Client,
        *,
        activity: bool = False,
        expected_id: UUID | None = None,
        ip: str | None = None,
    ) -> Session:
        body = Resolve(
            access_token=access_token,
            client=client,
            activity=activity,
            expected_id=expected_id,
            ip=ip,
        )
        return await _fetch("resolve", body.model_dump(), _session)


class RemoteSecurity:
    async def preview(self, account_id: UUID) -> SecurityPreview | None:
        return (await _fetch("security-preview", {"account_id": account_id}, _preview)).root


class ChatProfile(Base):
    __tablename__ = "chat_profiles"
    account_id: Mapped[UUID] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(32))
    display_name: Mapped[str] = mapped_column(String(80))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


async def project(session: AsyncSession, event: Event) -> None:
    if event.kind != "profile.changed":
        return
    change = insert(ChatProfile).values(
        account_id=event.key,
        username=event.payload["username"],
        display_name=event.payload["display_name"],
        updated_at=event.created_at,
    )
    await session.execute(
        change.on_conflict_do_update(
            index_elements=[ChatProfile.account_id],
            set_={
                field: change.excluded[field]
                for field in ("username", "display_name", "updated_at")
            },
            where=ChatProfile.updated_at < event.created_at,
        )
    )


class Directory:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def profiles(self, account_ids: set[UUID]) -> dict[UUID, Profile]:
        rows = await self.session.scalars(
            select(ChatProfile).where(ChatProfile.account_id.in_(account_ids))
        )
        return {r.account_id: Profile(r.account_id, r.username, r.display_name) for r in rows}

    async def prepare(self, ids: set[UUID]) -> None:
        # A first interaction may race the registration event. Never hold a
        # conversation lock or database connection during this request.
        async with self.session.begin():
            missing = ids - (await self.profiles(ids)).keys()
        if missing:
            result = await _fetch("profiles", {"ids": missing}, _profiles)
            if result:
                async with self.session.begin():
                    await self.session.execute(
                        insert(ChatProfile)
                        .values(
                            [
                                dict(
                                    account_id=p.account_id,
                                    username=p.username,
                                    display_name=p.display_name,
                                    updated_at=datetime.min.replace(tzinfo=UTC),
                                )
                                for p in result
                            ]
                        )
                        .on_conflict_do_nothing()
                    )

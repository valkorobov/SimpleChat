from collections.abc import Callable
from typing import Annotated, Literal, TypeAlias
from uuid import UUID

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from simplechat.conversations.application.use_cases.groups import GroupService, InviteView
from simplechat.conversations.domain import Role

from . import ChatResponse, OpenDirectRequest, PeerResponse


class GroupBody(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=100, pattern=r"^[^\x00]+$")
    description: str | None = Field(default=None, max_length=1000, pattern=r"^[^\x00]*$")


class RoleBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["admin", "member"]


class Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid")
    archived: StrictBool | None = None
    hidden: StrictBool | None = None
    pinned: StrictBool | None = None
    muted: StrictBool | None = None


class MemberResponse(PeerResponse):
    role: Role
    avatar_id: UUID | None = None


class MembersResponse(BaseModel):
    items: list[MemberResponse]
    invites: list[InviteView]


class InvitesResponse(BaseModel):
    items: list[InviteView]


class BlocksResponse(BaseModel):
    items: list[PeerResponse]


Membership = Annotated[UUID, Header(alias="X-Membership-Id")]


def make_router(get_service: Callable[..., object], get_actor: Callable[..., object]) -> APIRouter:
    router = APIRouter(tags=["groups"])
    # FastAPI reads Annotated metadata at runtime, before resolving lazy aliases.
    Actor: TypeAlias = Annotated[UUID, Depends(get_actor)]  # noqa: UP040
    Service: TypeAlias = Annotated[GroupService, Depends(get_service)]  # noqa: UP040

    @router.post("/chats/group")
    async def create(body: GroupBody, actor: Actor, svc: Service) -> ChatResponse:
        return ChatResponse.from_item(await svc.create(actor, body.title, body.description))

    @router.patch("/chats/{chat_id}", status_code=204)
    async def update(
        chat_id: UUID, body: GroupBody, mid: Membership, actor: Actor, svc: Service
    ) -> None:
        await svc.update(
            actor,
            chat_id,
            mid,
            body.title,
            body.description,
            "description" in body.model_fields_set,
        )

    @router.get("/chats/{chat_id}/members")
    async def members(chat_id: UUID, actor: Actor, svc: Service) -> MembersResponse:
        people, pending = await svc.members(actor, chat_id)
        return MembersResponse(
            items=[
                MemberResponse(
                    account_id=p.account_id,
                    username=p.username,
                    display_name=p.display_name,
                    role=role,
                    avatar_id=avatar_id,
                )
                for p, role, avatar_id in people
            ],
            invites=pending,
        )

    @router.post("/chats/{chat_id}/invites")
    async def invite(
        chat_id: UUID, body: OpenDirectRequest, mid: Membership, actor: Actor, svc: Service
    ) -> InviteView:
        return await svc.invite(actor, chat_id, mid, body.account_id)

    @router.delete("/chats/{chat_id}/invites/{invite_id}", status_code=204)
    async def revoke(
        chat_id: UUID, invite_id: UUID, mid: Membership, actor: Actor, svc: Service
    ) -> None:
        await svc.revoke(actor, chat_id, mid, invite_id)

    @router.get("/group-invites")
    async def invites(actor: Actor, svc: Service) -> InvitesResponse:
        return InvitesResponse(items=await svc.invites(actor))

    @router.post("/group-invites/{invite_id}/accept")
    async def accept(invite_id: UUID, actor: Actor, svc: Service) -> ChatResponse:
        return ChatResponse.from_item(await svc.accept(actor, invite_id))

    @router.post("/group-invites/{invite_id}/decline", status_code=204)
    async def decline(invite_id: UUID, actor: Actor, svc: Service) -> None:
        await svc.decline(actor, invite_id)

    @router.patch("/chats/{chat_id}/members/{account_id}", status_code=204)
    async def change_role(
        chat_id: UUID, account_id: UUID, body: RoleBody, mid: Membership, actor: Actor, svc: Service
    ) -> None:
        await svc.role(actor, chat_id, mid, account_id, body.role)

    @router.post("/chats/{chat_id}/transfer-ownership", status_code=204)
    async def transfer(
        chat_id: UUID, body: OpenDirectRequest, mid: Membership, actor: Actor, svc: Service
    ) -> None:
        await svc.role(actor, chat_id, mid, body.account_id, "owner")

    @router.delete("/chats/{chat_id}/members/{account_id}", status_code=204)
    async def remove(
        chat_id: UUID, account_id: UUID, mid: Membership, actor: Actor, svc: Service
    ) -> None:
        await svc.remove(actor, chat_id, mid, account_id)

    @router.post("/chats/{chat_id}/leave", status_code=204)
    async def leave(chat_id: UUID, mid: Membership, actor: Actor, svc: Service) -> None:
        await svc.remove(actor, chat_id, mid)

    @router.post("/chats/{chat_id}/close", status_code=204)
    async def close(chat_id: UUID, mid: Membership, actor: Actor, svc: Service) -> None:
        await svc.remove(actor, chat_id, mid, close=True)

    @router.patch("/chats/{chat_id}/preferences", status_code=204)
    async def preferences(
        chat_id: UUID, body: Preferences, mid: Membership, actor: Actor, svc: Service
    ) -> None:
        await svc.preferences(
            actor,
            chat_id,
            mid,
            hidden=body.hidden,
            archived=body.archived,
            muted=body.muted,
            pinned=body.pinned,
        )

    @router.get("/blocks")
    async def blocks(actor: Actor, svc: Service) -> BlocksResponse:
        return BlocksResponse(
            items=[
                PeerResponse.model_validate(p, from_attributes=True)
                for p in await svc.blocks(actor)
            ]
        )

    @router.put("/blocks/{account_id}", status_code=204)
    async def block(account_id: UUID, actor: Actor, svc: Service) -> None:
        await svc.block(actor, account_id, True)

    @router.delete("/blocks/{account_id}", status_code=204)
    async def unblock(account_id: UUID, actor: Actor, svc: Service) -> None:
        await svc.block(actor, account_id, False)

    return router

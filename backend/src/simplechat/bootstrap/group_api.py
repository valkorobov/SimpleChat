"""Only the SFU network calls the private admission and webhook endpoints."""

import hmac
import json
from collections.abc import Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, Response
from pydantic import BaseModel

from simplechat.bootstrap import directory
from simplechat.bootstrap.group_calls import GroupCalls, preview
from simplechat.calls.api.group_models import (
    Action,
    CreateMeeting,
    GroupCommand,
    GroupGuest,
    GroupLink,
    GroupOptions,
    GroupPreview,
    GroupResult,
    GuestKey,
)
from simplechat.calls.domain.groups import Principal, digest
from simplechat.identity.api.http import sessions
from simplechat.identity.domain.sessions import Session
from simplechat.shared import telemetry
from simplechat.shared.errors import AppError


class Admission(BaseModel):
    room: str
    identity: UUID
    screen: bool = False
    handshake: bool = False


def private(groups: GroupCalls) -> APIRouter:
    api = APIRouter(prefix="/internal/group-calls", include_in_schema=False)

    @api.post("/admit")
    async def admit(body: Admission, request: Request) -> dict[str, bool]:
        groups.enabled()
        headers = request.headers.getlist("authorization")
        if len(headers) != 1 or not hmac.compare_digest(
            headers[0].encode(), ("Bearer " + groups.config.guard).encode()
        ):
            raise AppError("forbidden", 403)
        try:
            uid = UUID(body.room.removeprefix("sc-"))
        except ValueError:
            return {"allowed": False}
        allowed = body.room == "sc-" + str(uid) and await groups.admit(
            uid, body.identity, body.screen, body.handshake
        )
        telemetry.metrics.group_admissions.add(
            1,
            {
                "stage": "handshake" if body.handshake else "session",
                "result": "allowed" if allowed else "denied",
            },
        )
        return {"allowed": allowed}

    @api.post("/webhook")
    async def webhook(request: Request) -> Response:
        groups.enabled()
        raw = await request.body()
        groups.sfu.verify(raw, request.headers.get("authorization", ""))
        try:
            event = json.loads(raw)
            uid = UUID(event["room"]["name"].removeprefix("sc-"))
            event_id = event["id"]
        except (ValueError, TypeError, KeyError, AttributeError):
            return Response(status_code=204)
        # Reconcile against current state instead of applying stale disconnects.
        key = groups.store.prefix + "event:" + digest(str(event_id))
        if await groups.store.db.set(key, "1", nx=True, ex=600):
            await groups.refresh(uid)
        return Response(status_code=204)

    return api


def public(groups: GroupCalls, current: Callable[..., object], web_origin: str) -> APIRouter:
    api = APIRouter(prefix="/calls/rooms", tags=["group calls"])

    async def anonymous(request: Request, client: sessions.ClientHeader) -> None:
        groups.enabled()
        sessions._check_transport(request, web_origin, client)
        peer = request.client.host if request.client else ""
        await groups.store.limit("preview:" + digest(peer), 180)

    async def participant(
        request: Request,
        client: sessions.ClientHeader,
        guest: Annotated[str | None, Header(alias="X-Room-Guest")] = None,
        expected_id: sessions.SessionHeader = None,
    ) -> Principal:
        groups.enabled()
        sessions._check_transport(request, web_origin, client)
        if guest is not None:
            if (
                client != "web"
                or expected_id
                or len(request.headers.getlist("x-room-guest")) != 1
                or sessions.ACCESS in request.cookies
            ):
                raise AppError("room_denied", 403)
            return await groups.guest_actor(guest)
        if not expected_id or len(request.headers.getlist("x-session-id")) != 1:
            raise AppError("session_id_required", 400)
        session = await directory.RemoteSessions().resolve(
            sessions._access(request, client), client, expected_id=expected_id
        )
        return Principal(session.account_id, session.session_id)

    @api.get("/config")
    async def options() -> GroupOptions:
        cfg = groups.config
        return GroupOptions(
            enabled=cfg.enabled and await groups.sfu.ready(),
            video=cfg.video,
            guests=cfg.guests,
            screen=cfg.screen,
            external=cfg.external,
            invites=cfg.invites,
            call_activities=cfg.call_activities,
            limit=cfg.limit,
        )

    @api.post("")
    async def create(body: CreateMeeting, session: Session = Depends(current)) -> GroupResult:
        return await groups.create(Principal(session.account_id, session.session_id), body)

    @api.get("/current")
    async def current_room(
        chat_id: UUID | None = None, session: Session = Depends(current)
    ) -> GroupResult:
        groups.enabled()
        uid = await groups.store.current(chat_id, session.account_id)
        if uid:
            try:
                result = await groups.execute(
                    uid,
                    Principal(session.account_id, session.session_id),
                    "snapshot",
                    GroupCommand(),
                )
                if result.room and (result.room.state == "active" or result.room.host):
                    return result
            except AppError as exc:
                if exc.status not in {403, 404}:
                    raise
        return GroupResult(room=None)

    @api.post("/preview", dependencies=[Depends(anonymous)])
    async def inspect_link(link: GroupLink) -> GroupPreview:
        return preview(await groups.lookup(link.code))

    @api.post("/guest", dependencies=[Depends(anonymous)])
    async def guest_access(data: GroupGuest, client: sessions.ClientHeader) -> GuestKey:
        if client != "web":
            raise AppError("room_denied", 403)
        return await groups.guest(data)

    @api.post("/{room_id}/{action}")
    async def command(
        room_id: UUID, action: Action, body: GroupCommand, actor: Principal = Depends(participant)
    ) -> GroupResult:
        return await groups.execute(room_id, actor, action, body)

    return api

"""Public FastAPI routes. Session resolution is supplied by the composition root."""

from collections.abc import Awaitable, Callable
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, WebSocket

from simplechat.calls.api.models import CallCommand, CallEndpoint, CallTicket, CreateCall
from simplechat.calls.api.signaling import SignalConnection
from simplechat.calls.application import CallSnapshot, Lifecycle
from simplechat.calls.application.ports import Policy
from simplechat.calls.domain import Actor
from simplechat.shared.errors import AppError


def router[P: Policy](
    calls: Lifecycle[P],
    web_origin: str,
    normal: Callable[..., object],
    participant: Callable[..., object],
    passive: Callable[..., object],
    ticket: Callable[[Actor, UUID, UUID], Awaitable[CallTicket]],
) -> APIRouter:
    api = APIRouter(prefix="/calls", tags=["calls"])

    @api.get("/current")
    async def current_call(
        actor: Actor = Depends(normal), x_call_endpoint: UUID | None = Header(None)
    ) -> CallSnapshot:
        return await calls.snapshot(actor, x_call_endpoint)

    @api.get("/{call_id}")
    async def call_state(
        call_id: UUID,
        actor: Actor = Depends(participant),
        x_call_endpoint: UUID | None = Header(None),
    ) -> CallSnapshot:
        return await calls.snapshot(actor, x_call_endpoint, call_id)

    @api.post("/{call_id}/presented", status_code=204)
    async def presented(
        call_id: UUID,
        request: Request,
        x_call_endpoint: UUID = Header(),
        actor: Actor = Depends(passive),
    ) -> None:
        if not actor.web or not calls.config.web_call_push:
            raise AppError("forbidden", 403)
        if len(request.headers.getlist("x-call-endpoint")) != 1:
            raise AppError("invalid_request", 400)
        await calls.presented(actor, call_id)

    @api.post("")
    async def place_call(
        data: CreateCall,
        actor: Actor = Depends(normal),
        x_call_video: Literal["1"] | None = Header(None),
    ) -> CallSnapshot:
        return await calls.dial(actor, data, x_call_video == "1")

    @api.post("/{call_id}/accept")
    async def accept_call(
        call_id: UUID,
        data: CallCommand,
        actor: Actor = Depends(participant),
        x_call_video: Literal["1"] | None = Header(None),
        x_call_answer: Literal["video"] | None = Header(None),
    ) -> CallSnapshot:
        return await calls.action(
            actor,
            call_id,
            data.endpoint_id,
            "accept",
            video=x_call_video == "1",
            answer_video=x_call_answer == "video",
        )

    @api.post("/{call_id}/decline")
    async def decline_call(
        call_id: UUID, data: CallCommand, actor: Actor = Depends(participant)
    ) -> CallSnapshot:
        return await calls.action(actor, call_id, data.endpoint_id, "decline")

    @api.post("/{call_id}/end")
    async def end_call(
        call_id: UUID, data: CallCommand, actor: Actor = Depends(participant)
    ) -> CallSnapshot:
        return await calls.action(actor, call_id, data.endpoint_id, "end")

    @api.post("/{call_id}/ticket", response_model_exclude_none=True)
    async def call_ticket(
        call_id: UUID, data: CallEndpoint, actor: Actor = Depends(participant)
    ) -> CallTicket:
        return await ticket(actor, call_id, data.endpoint_id)

    @api.websocket("/signal")
    async def signal(socket: WebSocket) -> None:
        await SignalConnection(
            socket, calls.store, calls.check, lambda room: calls.config.supports_media_v2(room)
        ).serve(web_origin)

    return api

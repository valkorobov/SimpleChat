import asyncio
from collections.abc import Callable
from contextlib import aclosing, suppress
from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from simplechat.shared import telemetry
from simplechat.shared.errors import AppError
from simplechat.sync.application.ports.outbound import (
    ResyncRequired,
    SignalSource,
    SocketAccess,
)
from simplechat.sync.application.use_cases import WatchChanges
from simplechat.sync.application.use_cases.presence import (
    Heartbeat,
    PresenceScope,
    PresenceService,
    Renewals,
)
from simplechat.sync.domain import PresenceChange, UserChange


class TicketFrame(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    ticket: str = Field(min_length=1, max_length=1024)


class PongFrame(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    v: Literal[1]
    type: Literal["pong"]


class ContactPresence(BaseModel):
    chat_id: UUID
    online: bool
    last_seen_at: datetime | None


class PresenceResponse(BaseModel):
    server_time: datetime
    items: list[ContactPresence]


def presence_router(
    get_presence: Callable[..., object], get_actor: Callable[..., object]
) -> APIRouter:
    router = APIRouter()

    @router.get("/presence", tags=["chats"])
    async def presence(
        service: PresenceService = Depends(get_presence), actor: UUID = Depends(get_actor)
    ) -> PresenceResponse:
        page = await service.visible(actor)
        return PresenceResponse(
            server_time=page.server_time,
            items=[
                ContactPresence(chat_id=chat, online=last is None, last_seen_at=last)
                for chat, last in page.by_chat.items()
            ],
        )

    return router


async def _send(
    socket: WebSocket, watch: WatchChanges, ticket: str, web: bool, heartbeat: Heartbeat | None
) -> None:
    async with aclosing(watch.stream(ticket, web, heartbeat)) as stream:
        async for change in stream:
            async with asyncio.timeout(5):
                if change is None:
                    ready: dict[str, object] = {"v": 1, "type": "ready"}
                    if heartbeat:
                        ready["presence"] = True
                    await socket.send_json(ready)
                elif change == "ping":
                    await socket.send_json({"v": 1, "type": "ping"})
                else:
                    with telemetry.span("websocket.send", linked=True):
                        if isinstance(change, PresenceChange):
                            await socket.send_json({"v": 1, "type": "presence.changed"})
                        elif isinstance(change, UserChange):
                            await socket.send_json({"v": 1, "type": "user.changed"})
                        else:
                            await socket.send_json(
                                {
                                    "v": 1,
                                    "type": "chat.changed",
                                    "chat_id": str(change.chat_id),
                                    "last_event_seq": str(change.seq),
                                }
                            )
                        telemetry.metrics.sent.add(1)


async def _receive(socket: WebSocket, heartbeat: Heartbeat | None) -> None:
    while True:
        frame = await socket.receive()
        if frame["type"] == "websocket.disconnect":
            if heartbeat and frame.get("code") == 1006:
                heartbeat.lost()
            return
        text = frame.get("text")
        if not heartbeat or not isinstance(text, str) or len(text.encode()) > 4096:
            raise AppError("unexpected_frame")
        PongFrame.model_validate_json(text)
        heartbeat.pong()


async def _serve(
    socket: WebSocket, watch: WatchChanges, web: bool, heartbeat: Heartbeat | None
) -> None:
    async with asyncio.timeout(5):
        frame = await socket.receive()
    if frame["type"] == "websocket.disconnect":
        return
    body = frame.get("text")
    if not isinstance(body, str) or len(body.encode()) > 4096:
        await socket.close(code=1009 if isinstance(body, str) else 1003)
        return
    ticket = TicketFrame.model_validate_json(body).ticket
    sender = asyncio.create_task(_send(socket, watch, ticket, web, heartbeat))
    receiver = asyncio.create_task(_receive(socket, heartbeat))
    try:
        # The client may disconnect while the server is waiting for its first notification.
        done, _ = await asyncio.wait((sender, receiver), return_when=asyncio.FIRST_COMPLETED)
        if sender in done:
            await sender
        else:
            await receiver
    finally:
        sender.cancel()
        receiver.cancel()
        await asyncio.gather(sender, receiver, return_exceptions=True)


def make_router(
    runtime: SignalSource,
    access: SocketAccess,
    web_origin: str,
    presence: PresenceScope | None = None,
) -> APIRouter:
    router = APIRouter()
    watch = WatchChanges(runtime, access)
    renewals = Renewals(presence) if presence else None

    @router.websocket("/events")
    async def events(socket: WebSocket) -> None:
        origins = socket.headers.getlist("origin")
        clients = socket.headers.getlist("x-simplechat-client")
        # SocketRocket may synthesize Origin on iOS. Browser WebSocket cannot
        # set this custom header. Tickets are always bound to the client type.
        web = clients == ["web"] or (not clients and bool(origins))
        if (
            clients not in ([], ["ios"], ["web"])
            or len(origins) > 1
            or (web and origins != [web_origin])
        ):
            await socket.close(code=1008)
            return
        await socket.accept()
        with suppress(WebSocketDisconnect, OSError):
            try:
                heartbeat = (
                    Heartbeat(renewals)
                    if renewals and socket.query_params.get("presence") == "1"
                    else None
                )
                await _serve(socket, watch, web, heartbeat)
            except (AppError, ValidationError):
                await socket.close(code=1008)
            except (ResyncRequired, TimeoutError):
                await socket.close(code=1013)

    return router

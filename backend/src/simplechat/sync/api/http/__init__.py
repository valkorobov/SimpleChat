import asyncio
import os
from collections.abc import Callable
from contextlib import aclosing, suppress
from time import time
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from simplechat.shared import telemetry
from simplechat.shared.errors import AppError
from simplechat.sync.application.ports.outbound import (
    ResyncRequired,
    SignalSource,
    SocketAccess,
)
from simplechat.sync.application.ports.outbound.presence import PresenceClient
from simplechat.sync.application.use_cases import WatchChanges
from simplechat.sync.application.use_cases.presence import (
    Heartbeat,
    Renewals,
)
from simplechat.sync.application.use_cases.typing import Typing, TypingConnection, TypingRelay
from simplechat.sync.domain import CallChange, PresenceChange, UserChange


class TicketFrame(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    ticket: str = Field(min_length=1, max_length=1024)


class PongFrame(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    v: int = Field(ge=1, le=1)
    type: Literal["pong"]


class TypingFrame(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    v: int = Field(ge=1, le=1)
    type: Literal["typing"]
    chat_id: UUID
    membership_id: UUID
    active: bool


_inbound: TypeAdapter[PongFrame | TypingFrame] = TypeAdapter(PongFrame | TypingFrame)  # type: ignore[arg-type]


async def _send(
    socket: WebSocket,
    watch: WatchChanges,
    ticket: str,
    web: bool,
    heartbeat: Heartbeat | None,
    calls: Callable[[UUID], bool] | None,
    video: Callable[[UUID], bool] | None,
    typing: TypingConnection | None,
    lock: asyncio.Lock,
) -> None:
    rooms = socket.query_params.get("rooms") == "1" and os.getenv("SIMPLECHAT_GROUP_CALLS") == "1"
    async with aclosing(watch.stream(ticket, web, heartbeat, calls, video, typing)) as stream:
        async for change in stream:
            async with asyncio.timeout(5), lock:
                if change is None or change == "calls" or change == "video":
                    ready: dict[str, object] = {"v": 1, "type": "ready"}
                    if rooms:
                        ready["group_calls"] = True
                    if change is not None:
                        ready["calls"] = True
                    if change == "video":
                        ready["video"] = True
                    if heartbeat:
                        ready["presence"] = True
                    if typing:
                        ready["typing"] = True
                    await socket.send_json(ready)
                    if typing:
                        typing.ready.set()
                elif change == "ping":
                    await socket.send_json({"v": 1, "type": "ping"})
                elif isinstance(change, CallChange) and change.group and not rooms:
                    continue
                else:
                    with telemetry.span("websocket.send", linked=True):
                        if isinstance(change, CallChange) and change.group:
                            await socket.send_json({"v": 1, "type": "room.changed"})
                        elif isinstance(change, CallChange):
                            await socket.send_json({"v": 1, "type": "call.changed"})
                        elif isinstance(change, PresenceChange):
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


async def _receive(
    socket: WebSocket, heartbeat: Heartbeat | None, typing: TypingConnection | None
) -> None:
    while True:
        frame = await socket.receive()
        if frame["type"] == "websocket.disconnect":
            if heartbeat and frame.get("code") == 1006:
                heartbeat.lost()
            return
        text = frame.get("text")
        if not isinstance(text, str) or len(text.encode()) > 4096:
            raise AppError("unexpected_frame")
        item = _inbound.validate_json(text)
        if isinstance(item, TypingFrame) and typing:
            typing.submit(item.chat_id, item.membership_id, item.active)
        elif isinstance(item, PongFrame) and heartbeat:
            heartbeat.pong()
        else:
            raise AppError("unexpected_frame")


async def _serve(
    socket: WebSocket,
    watch: WatchChanges,
    web: bool,
    heartbeat: Heartbeat | None,
    calls: Callable[[UUID], bool] | None,
    video: Callable[[UUID], bool] | None,
    typing: TypingConnection | None,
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
    lock = asyncio.Lock()

    async def deliver(event: Typing) -> None:
        # Never queue typing behind a busy socket or hold the lock during RPCs.
        if lock.locked() or event.expires <= time():
            return
        async with lock, asyncio.timeout(5):
            await socket.send_json(
                {
                    "v": 1,
                    "type": "typing",
                    "chat_id": str(event.chat_id),
                    "source": str(event.source),
                    "active": event.active,
                }
            )
            telemetry.metrics.typing.add(1, {"result": "delivered"})

    tasks = [
        asyncio.create_task(
            _send(socket, watch, ticket, web, heartbeat, calls, video, typing, lock)
        ),
        asyncio.create_task(_receive(socket, heartbeat, typing)),
    ]
    if typing:
        tasks.extend(
            [asyncio.create_task(typing.publish()), asyncio.create_task(typing.deliver(deliver))]
        )
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            await task
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def make_router(
    runtime: SignalSource,
    access: SocketAccess,
    web_origin: str,
    presence: PresenceClient | None = None,
    *,
    calls: Callable[[UUID], bool] | None = None,
    video: Callable[[UUID], bool] | None = None,
    typing: TypingRelay | None = None,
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
                await _serve(
                    socket,
                    watch,
                    web,
                    heartbeat,
                    calls if socket.query_params.get("calls") == "1" else None,
                    video if socket.query_params.get("video") == "1" else None,
                    TypingConnection(typing)
                    if typing and socket.query_params.get("typing") == "1"
                    else None,
                )
            except (AppError, ValidationError):
                await socket.close(code=1008)
            except (ResyncRequired, TimeoutError):
                await socket.close(code=1013)

    return router

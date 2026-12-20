import asyncio
from contextlib import aclosing, suppress

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from simplechat.shared.errors import AppError
from simplechat.sync.application.ports.outbound import (
    ResyncRequired,
    SignalSource,
    SocketAccess,
)
from simplechat.sync.application.use_cases import WatchChanges
from simplechat.sync.domain import UserChange


class TicketFrame(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    ticket: str = Field(min_length=1, max_length=1024)


async def _send(socket: WebSocket, watch: WatchChanges, ticket: str, web: bool) -> None:
    async with aclosing(watch.stream(ticket, web)) as stream:
        async for change in stream:
            async with asyncio.timeout(5):
                if change is None:
                    await socket.send_json({"v": 1, "type": "ready"})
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


async def _serve(socket: WebSocket, watch: WatchChanges, web: bool) -> None:
    async with asyncio.timeout(5):
        frame = await socket.receive()
    if frame["type"] == "websocket.disconnect":
        return
    body = frame.get("text")
    if not isinstance(body, str) or len(body.encode()) > 4096:
        await socket.close(code=1009 if isinstance(body, str) else 1003)
        return
    ticket = TicketFrame.model_validate_json(body).ticket
    sender = asyncio.create_task(_send(socket, watch, ticket, web))
    receiver = asyncio.create_task(socket.receive())
    try:
        # The client may disconnect while the server is waiting for its first notification.
        done, _ = await asyncio.wait((sender, receiver), return_when=asyncio.FIRST_COMPLETED)
        if sender in done:
            await sender
        elif receiver.result()["type"] != "websocket.disconnect":
            # The ticket is the only inbound application frame in v1.
            raise AppError("unexpected_frame")
    finally:
        sender.cancel()
        receiver.cancel()
        await asyncio.gather(sender, receiver, return_exceptions=True)


def make_router(runtime: SignalSource, access: SocketAccess, web_origin: str) -> APIRouter:
    router = APIRouter()
    watch = WatchChanges(runtime, access)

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
                await _serve(socket, watch, web=web)
            except (AppError, ValidationError):
                await socket.close(code=1008)
            except (ResyncRequired, TimeoutError):
                await socket.close(code=1013)

    return router

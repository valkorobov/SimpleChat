"""One ordered, private, ephemeral signaling channel per accepted WebRTC call."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field, RootModel, ValidationError
from redis.exceptions import RedisError

from simplechat.shared import telemetry
from simplechat.shared.errors import AppError
from simplechat.sync.infrastructure.calls import CallStore, Room, Side

PING_INTERVAL = 8


class Frame(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Handshake(Frame):
    ticket: str = Field(min_length=16, max_length=128, repr=False)


class PingReply(Frame):
    type: Literal["pong"]


class Restart(Frame):
    type: Literal["restart"]
    generation: int = Field(gt=0)


class Description(Frame):
    type: Literal["offer", "answer"]
    generation: int = Field(gt=0)
    sdp: str = Field(min_length=1, max_length=49152, repr=False)


class Candidate(Frame):
    type: Literal["ice"]
    generation: int = Field(gt=0)
    candidate: str = Field(max_length=4096, repr=False)
    sdpMid: str | None = Field(default=None, max_length=128)
    sdpMLineIndex: int | None = Field(default=None, ge=0, le=128)


class Connected(Frame):
    type: Literal["connected"]
    generation: int = Field(gt=0)
    route: Literal["direct", "relay", "unknown"]


type WireFrame = Annotated[
    PingReply | Restart | Description | Candidate | Connected, Field(discriminator="type")
]


class Incoming(RootModel[WireFrame]):
    pass


@dataclass
class SignalConnection:
    socket: WebSocket
    store: CallStore
    check: Callable[[Room], Awaitable[object]]

    async def serve(self, web_origin: str) -> None:
        clients = self.socket.headers.getlist("x-simplechat-client")
        origins = self.socket.headers.getlist("origin")
        web = clients != ["ios"]
        if (
            clients not in ([], ["web"], ["ios"])
            or (web and origins != [web_origin])
            or len(origins) > 1
        ):
            await self.socket.close(code=1008)
            return
        await self.socket.accept()
        with suppress(WebSocketDisconnect, OSError):
            try:
                async with asyncio.timeout(6):
                    data = await self.read(1024)
                    hello = Handshake.model_validate_json(data)
                    room, side = await self.store.consume(hello.ticket, web)
                    await self.check(room)
                await self.run(room, side)
                await self.socket.close(code=1000)
            except (ValueError, ValidationError, AppError):
                await self.socket.close(code=1008)
            except (RedisError, TimeoutError):
                await self.socket.close(code=1013)

    async def read(self, limit: int) -> str:
        frame = await self.socket.receive()
        if frame["type"] == "websocket.disconnect":
            raise WebSocketDisconnect
        raw = frame.get("text")
        if not isinstance(raw, str) or len(raw.encode()) > limit:
            raise ValueError
        return raw

    async def send(self, payload: str) -> None:
        async with asyncio.timeout(4):
            await self.socket.send_text(payload)

    async def run(self, room: Room, side: Side) -> None:
        sid = uuid4().hex
        key = self.store.keys(room)[3]
        async with self.store.redis.pubsub() as bus:
            await bus.subscribe(key)
            ack = await bus.get_message(timeout=2)
            if not ack or ack["type"] != "subscribe":
                raise TimeoutError
            # Subscribe before joining, so neither the start frame nor the
            # first offer can be lost when the two channels race each other.
            if await self.store.signal(room, side, sid, "join") < 0:
                raise AppError("call_gone", 409)
            frames: asyncio.Queue[tuple[str, str]] = asyncio.Queue(64)

            async def incoming() -> None:
                while True:
                    await frames.put(("client", await self.read(65536)))

            async def outgoing() -> None:
                while True:
                    message = await bus.get_message(timeout=5)
                    if message is None:
                        await bus.ping()
                        message = await bus.get_message(timeout=3)
                        if not message:
                            raise TimeoutError
                    if message["type"] == "pong":
                        continue
                    if message["type"] != "message":
                        # Resubscribe implies a possible gap. Force a new negotiation.
                        raise TimeoutError
                    await frames.put(("server", message["data"]))

            tasks = [
                asyncio.create_task(incoming()),
                asyncio.create_task(outgoing()),
                asyncio.create_task(self.exchange(room, side, sid, frames)),
            ]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await self.store.signal(room, side, sid, "leave")

    async def exchange(
        self, room: Room, side: Side, sid: str, frames: asyncio.Queue[tuple[str, str]]
    ) -> None:
        async def signal(action: str, gen: int = 0, body: str = "") -> int:
            return await self.store.signal(room, side, sid, action, gen, body)

        await self.send('{"type":"ready"}')
        monotonic = asyncio.get_running_loop().time
        generation = seq = 0
        ping = monotonic() + PING_INTERVAL
        pending = False
        started = window = monotonic()
        count = restarts = 0
        connected = False
        while True:
            if monotonic() >= ping:
                if pending:
                    raise TimeoutError
                try:
                    await self.check(room)
                except AppError as error:
                    if error.status < 500:
                        await self.send('{"type":"ended"}')
                        return
                    raise TimeoutError from None
                if await signal("pulse") < 0:
                    await self.send('{"type":"ended"}')
                    return
                pending = True
                ping = monotonic() + PING_INTERVAL
                await self.send('{"type":"ping"}')
            try:
                async with asyncio.timeout_at(ping):
                    source, raw = await frames.get()
            except TimeoutError:
                continue
            if source == "server":
                message = json.loads(raw)
                if message.get("type") == "ended":
                    await self.send(raw)
                    return
                if message.get("type") == "start":
                    if message[side] != sid:
                        return
                    generation = message["generation"]
                    seq = 0
                    started = monotonic()
                    connected = False
                    await self.send(json.dumps({"type": "start", "generation": generation}))
                elif message["to"] == side:
                    seq += 1
                    if message["seq"] != seq:
                        raise TimeoutError
                    await self.send(message["body"])
                continue
            if monotonic() - window >= 10:
                window = monotonic()
                count = restarts = 0
            count += 1
            if count > 200:
                raise ValueError
            frame = Incoming.model_validate_json(raw).root
            if isinstance(frame, PingReply):
                if not pending:
                    raise ValueError
                pending = False
                continue
            if generation == 0 or frame.generation != generation:
                continue
            if isinstance(frame, Connected):
                if not connected:
                    connected = True
                    telemetry.metrics.call_connect.record(
                        monotonic() - started, {"route": frame.route, "side": side}
                    )
                continue
            if isinstance(frame, Restart):
                restarts += 1
                if restarts > 3:
                    raise ValueError
                result = await signal("restart", generation)
            else:
                if isinstance(frame, Description) and (side == "caller") != (frame.type == "offer"):
                    raise ValueError
                result = await signal("frame", generation, frame.model_dump_json())
            if result < 0:
                return

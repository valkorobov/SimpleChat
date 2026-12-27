"""One ordered, private, ephemeral signaling channel per accepted WebRTC call."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Annotated, Literal, Self
from uuid import UUID, uuid4

from fastapi import WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field, RootModel, ValidationError, model_validator
from redis.exceptions import RedisError

from simplechat.shared import telemetry
from simplechat.shared.errors import AppError
from simplechat.sync.infrastructure.calls import CallStore, Room, Side

PING_INTERVAL = 8
CONSENT_TIMEOUT = 20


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


# Keep UUID spelling intact when relaying an acknowledgement between Swift
# and the browser. Neither endpoint has to canonicalize IDs minted by its peer.
type RequestId = Annotated[str, Field(pattern=r"(?i)^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$")]


class MediaState(Frame):
    type: Literal["media"]
    generation: int = Field(gt=0)
    camera: Literal["off", "requested", "on", "paused"]
    request_id: RequestId | None = None
    reply_to: RequestId | None = None
    receive: bool

    @model_validator(mode="after")
    def matching_ids(self) -> Self:
        if (self.camera == "off") != (self.request_id is None):
            raise ValueError("A camera request must identify the active source")
        if self.receive and self.reply_to is None:
            raise ValueError("Consent must identify a camera request")
        return self


class MediaStateV2(Frame):
    type: Literal["media_v2"]
    generation: int = Field(gt=0)
    source: Literal["none", "camera", "screen"]
    state: Literal["off", "requested", "on", "paused"]
    request_id: RequestId | None
    reply_to: RequestId | None
    receive: bool
    receive_limit: Literal["auto", "480p", "360p"]

    @model_validator(mode="after")
    def matching_ids(self) -> Self:
        off = self.state == "off"
        if off != (self.source == "none") or off != (self.request_id is None):
            raise ValueError("An active source requires its own request")
        if self.receive and self.reply_to is None:
            raise ValueError("Consent must identify a peer request")
        return self


@dataclass
class MediaSession:
    """Validate one sender and replies addressed to it on the same socket.

    The exchange loop serializes both directions. The peer runs its own
    independent check, even on another replica. No consent survives start.
    """

    source: str = "none"
    request_id: UUID | None = None
    expires: float = 0
    consent: bool | None = None
    seen: set[UUID] = field(default_factory=set)

    def sending(self, frame: MediaStateV2, now: float) -> bool:
        if frame.request_id is None:
            self.request_id = None
            self.source = "none"
            self.consent = None
            return True
        key = UUID(frame.request_id)
        if key != self.request_id:
            if frame.state != "requested" or key in self.seen:
                return False
            self.seen.add(key)
            self.request_id = key
            self.source = frame.source
            self.expires = now + CONSENT_TIMEOUT
            self.consent = None
        if self.source != frame.source:
            return False
        return self.consent is True or (
            self.consent is None and frame.state == "requested" and now < self.expires
        )

    def incoming(self, frame: MediaStateV2, now: float) -> MediaStateV2:
        if frame.reply_to is None:
            return frame
        if (
            UUID(frame.reply_to) != self.request_id
            or (self.consent is None and now >= self.expires)
            or (self.consent is False and frame.receive)
        ):
            # A stop or source change can cross an acknowledgement in flight.
            # Keep the peer's own video and bandwidth limit in that snapshot.
            return frame.model_copy(update={"reply_to": None, "receive": False})
        self.consent = frame.receive
        return frame


class VideoFrame(Frame):
    type: Literal["video_frame"]
    generation: int = Field(gt=0)
    elapsed_ms: int = Field(ge=0, le=86_400_000)


type WireFrame = Annotated[
    PingReply
    | Restart
    | Description
    | Candidate
    | Connected
    | MediaState
    | MediaStateV2
    | VideoFrame,
    Field(discriminator="type"),
]


class Incoming(RootModel[WireFrame]):
    pass


@dataclass
class SignalConnection:
    socket: WebSocket
    store: CallStore
    check: Callable[[Room], Awaitable[object]]
    supports_media_v2: Callable[[Room], bool]

    def use_media_v2(self, room: Room) -> bool:
        return self.socket.query_params.getlist("media") == ["2"] and self.supports_media_v2(room)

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
            joined = await self.store.signal(
                room, side, sid, "join", media_v2=self.use_media_v2(room)
            )
            if joined < 0:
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
            return await self.store.signal(
                room,
                side,
                sid,
                action,
                gen,
                body,
                media_v2=action == "restart" and self.use_media_v2(room),
            )

        await self.send('{"type":"ready"}')
        monotonic = asyncio.get_running_loop().time
        generation = seq = 0
        ping = monotonic() + PING_INTERVAL
        pending = False
        started = window = monotonic()
        count = restarts = media_count = 0
        connected = decoded = False
        camera = "off"
        media: MediaSession | None = None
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
                    connected = decoded = False
                    camera = "off"
                    start = {"type": "start", "generation": generation}
                    media = None
                    if message.get("media_version") == 2:
                        start["media_version"] = 2
                        media = MediaSession()
                    await self.send(json.dumps(start))
                elif message["to"] == side:
                    leaving = "peer_left" in message
                    if leaving and (
                        message["socket"] != sid
                        or message["peer_left"] != generation
                        or media is None
                    ):
                        continue
                    seq += 1
                    if message["seq"] != seq:
                        raise TimeoutError
                    if leaving:
                        await self.send(json.dumps({"type": "peer_left", "generation": generation}))
                        generation = 0
                        media = None
                        continue
                    body = message["body"]
                    if media is not None:
                        peer = Incoming.model_validate_json(body).root
                        if isinstance(peer, MediaStateV2):
                            body = media.incoming(peer, monotonic()).model_dump_json()
                    await self.send(body)
                continue
            if monotonic() - window >= 10:
                window = monotonic()
                count = restarts = media_count = 0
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
            if isinstance(frame, MediaState | MediaStateV2 | VideoFrame):
                media_count += 1
                if not room.video_enabled or media_count > 40 or len(raw.encode()) > 1024:
                    raise ValueError
                if isinstance(frame, VideoFrame):
                    if not decoded:
                        decoded = True
                        telemetry.metrics.video_frame.record(
                            frame.elapsed_ms / 1000, {"side": side}
                        )
                    continue
                if isinstance(frame, MediaStateV2):
                    if media is None:
                        raise ValueError
                    if not media.sending(frame, monotonic()):
                        continue
                    state = frame.state if frame.source == "camera" else "off"
                else:
                    if media is not None:
                        raise ValueError
                    state = frame.camera
                if state != camera:
                    telemetry.metrics.camera_changes.add(
                        1, {"previous": camera, "state": state, "side": side}
                    )
                    camera = state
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

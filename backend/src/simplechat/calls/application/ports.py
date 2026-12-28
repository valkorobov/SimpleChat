"""External capabilities required by the call lifecycle."""

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager
from typing import Protocol
from uuid import UUID

from simplechat.calls.domain import Endpoint, Media, Room, Side


class Policy(Protocol):
    @property
    def web_call_push(self) -> bool: ...
    def supports(self, uid: UUID) -> bool: ...
    def video_pair(self, caller: UUID, recipient: UUID) -> bool: ...
    def supports_media_v2(self, room: Room) -> bool: ...


class DialRequest(Protocol):
    chat_id: UUID
    membership_id: UUID
    request_id: UUID
    endpoint_id: UUID
    requested_media: Media


class Signaling(Protocol):
    def listen(self, room: Room) -> AbstractAsyncContextManager[AsyncIterator[str]]: ...
    async def signal(
        self,
        room: Room,
        side: Side,
        socket: str,
        action: str,
        generation: int = 0,
        payload: str = "",
        *,
        media_v2: bool = False,
    ) -> int: ...
    async def consume(self, ticket: str, web: bool) -> tuple[Room, Side]: ...


class Reservations(Signaling, Protocol):
    async def draining(self) -> bool: ...
    async def ttl(self, room: Room) -> int: ...
    async def create(
        self,
        endpoint: Endpoint,
        recipient: UUID,
        chat: UUID,
        membership: UUID,
        request: UUID,
        *,
        caller_video: bool = False,
        requested_media: Media = "audio",
    ) -> tuple[Room, bool]: ...
    async def current(self, account: UUID) -> Room | None: ...
    async def get(self, cid: UUID) -> Room | None: ...
    async def change(self, room: Room, replacement: Room | None, reason: str) -> bool: ...
    async def accept(
        self,
        room: Room,
        endpoint: Endpoint,
        *,
        callee_video: bool = False,
        answer_video: bool = False,
    ) -> Room: ...
    async def issue(self, room: Room, side: Side) -> str: ...
    async def acknowledge(self, room: Room, sid: UUID) -> None: ...
    async def acknowledged(self, room: Room) -> list[UUID]: ...
    async def web_presented(self, room: Room, sid: UUID) -> bool: ...
    async def claim_web_ring(
        self, room: Room, sid: UUID, binding: UUID, retry_token: UUID | None = None
    ) -> tuple[UUID, UUID] | None: ...

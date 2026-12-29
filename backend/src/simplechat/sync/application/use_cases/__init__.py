import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import nullcontext
from typing import Literal
from uuid import UUID

from simplechat.shared.errors import AppError
from simplechat.sync.application.ports.outbound import SignalSource, SocketAccess
from simplechat.sync.application.use_cases.presence import Heartbeat
from simplechat.sync.application.use_cases.typing import TypingConnection
from simplechat.sync.domain import CallChange, Change, PresenceChange, UserChange


class WatchChanges:
    def __init__(self, source: SignalSource, access: SocketAccess) -> None:
        self._source = source
        self._access = access

    async def stream(
        self,
        ticket: str,
        web: bool,
        heartbeat: Heartbeat | None = None,
        calls: Callable[[UUID], bool] | None = None,
        video: Callable[[UUID], bool] | None = None,
        typing: TypingConnection | None = None,
    ) -> AsyncGenerator[Change | Literal["ping", "calls", "video"] | None]:
        grant = await self._access.consume(ticket, web)
        if not await self._access.active(grant):
            raise AppError("session_expired", 401)
        if typing:
            typing.grant = grant
        async with heartbeat.online(grant.account_id) if heartbeat else nullcontext():
            with (
                self._source.subscribe(grant.account_id) as signals,
                typing.relay.subscribe(typing) if typing else nullcontext(),
            ):
                # Negotiate only after verifying the ticket and subscribing.
                enabled = calls is not None and calls(grant.account_id)
                if enabled and video is not None and video(grant.account_id):
                    yield "video"
                else:
                    yield "calls" if enabled else None
                while True:
                    change = None
                    try:
                        async with asyncio.timeout(2):
                            change = await signals.get()
                    except TimeoutError:
                        pass
                    with signals.delivery() if change is not None else nullcontext():
                        if not await self._access.active(grant):
                            raise AppError("session_expired", 401)
                        if isinstance(change, PresenceChange):
                            if heartbeat and change.account_id == grant.account_id:
                                yield change
                        elif isinstance(change, CallChange):
                            if (enabled or change.group) and change.account_id == grant.account_id:
                                yield change
                        elif isinstance(change, UserChange):
                            if change.account_id == grant.account_id:
                                yield change
                        elif change is not None and await self._access.member(
                            grant, change.chat_id
                        ):
                            yield change
                    if heartbeat and await heartbeat.ping_due():
                        yield "ping"

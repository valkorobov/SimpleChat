import asyncio
from collections.abc import AsyncGenerator
from contextlib import nullcontext
from typing import Literal

from simplechat.shared.errors import AppError
from simplechat.sync.application.ports.outbound import SignalSource, SocketAccess
from simplechat.sync.application.use_cases.presence import Heartbeat
from simplechat.sync.domain import Change, PresenceChange, UserChange


class WatchChanges:
    def __init__(self, source: SignalSource, access: SocketAccess) -> None:
        self._source = source
        self._access = access

    async def stream(
        self, ticket: str, web: bool, heartbeat: Heartbeat | None = None
    ) -> AsyncGenerator[Change | Literal["ping"] | None]:
        grant = await self._access.consume(ticket, web)
        if not await self._access.active(grant):
            raise AppError("session_expired", 401)
        async with heartbeat.online(grant.account_id) if heartbeat else nullcontext():
            with self._source.subscribe(grant.account_id) as signals:
                yield None  # Subscribe before acknowledging the ticket.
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
                        elif isinstance(change, UserChange):
                            if change.account_id == grant.account_id:
                                yield change
                        elif change is not None and await self._access.member(
                            grant, change.chat_id
                        ):
                            yield change
                    if heartbeat and await heartbeat.ping_due():
                        yield "ping"

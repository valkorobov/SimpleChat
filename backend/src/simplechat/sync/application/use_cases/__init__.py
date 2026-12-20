import asyncio
from collections.abc import AsyncGenerator

from simplechat.shared.errors import AppError
from simplechat.sync.application.ports.outbound import SignalSource, SocketAccess
from simplechat.sync.domain import Change, UserChange


class WatchChanges:
    def __init__(self, source: SignalSource, access: SocketAccess) -> None:
        self._source = source
        self._access = access

    async def stream(self, ticket: str, web: bool) -> AsyncGenerator[Change | None]:
        grant = await self._access.consume(ticket, web)
        if not await self._access.active(grant):
            raise AppError("session_expired", 401)
        with self._source.subscribe(grant.account_id) as signals:
            yield None  # The subscription must already exist when we acknowledge the ticket.
            while True:
                change = None
                try:
                    async with asyncio.timeout(2):
                        change = await signals.get()
                except TimeoutError:
                    pass
                if not await self._access.active(grant):
                    raise AppError("session_expired", 401)
                if isinstance(change, UserChange):
                    if change.account_id == grant.account_id:
                        yield change
                elif change is not None and await self._access.member(grant, change.chat_id):
                    yield change

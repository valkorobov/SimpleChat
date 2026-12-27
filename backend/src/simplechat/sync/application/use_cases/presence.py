import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from time import monotonic
from uuid import UUID, uuid4

from simplechat.shared.errors import AppError
from simplechat.sync.application.ports.outbound import ResyncRequired
from simplechat.sync.application.ports.outbound.presence import PresenceClient

PING_INTERVAL = 10
BATCH_SIZE = 500


class Renewals:
    """Share a bounded request across pongs validated in this event loop turn."""

    def __init__(self, client: PresenceClient) -> None:
        self.client = client
        self._pending: set[UUID] = set()
        self._batch: asyncio.Task[set[UUID]] | None = None

    def submit(self, connection: UUID) -> asyncio.Task[set[UUID]]:
        if self._batch is None or len(self._pending) == BATCH_SIZE:
            self._pending = set()
            self._batch = asyncio.create_task(self._flush(self._pending))
        self._pending.add(connection)
        return self._batch

    async def _flush(self, connections: set[UUID]) -> set[UUID]:
        if connections is self._pending:
            self._batch = None
        return await self.client.renew(connections)


class Heartbeat:
    """One authenticated foreground socket. Only the server can start a pulse."""

    def __init__(self, renewals: Renewals) -> None:
        self._renewals = renewals
        self._id = uuid4()
        self._next = 0.0
        self._waiting = False
        self._received = False
        self._lost = False
        self._registered = False
        self._account: UUID
        self._pending: asyncio.Task[set[UUID]] | None = None

    @asynccontextmanager
    async def online(self, account: UUID) -> AsyncIterator[None]:
        self._account = account
        try:
            # Only the initial registration precedes ready. Bound its delay
            # separately from renewals and recovery running in the background.
            try:
                async with asyncio.timeout(1):
                    self._registered = await self._renewals.client.connect(account, self._id)
            except TimeoutError:
                self._registered = False
            self._next = monotonic() + PING_INTERVAL
            yield
        finally:
            # Close only after the in-flight write. A cancelled socket must not
            # cancel another tab's renewal. The lease also expires on its own.
            if self._pending:
                await asyncio.shield(self._pending)
            await self._renewals.client.disconnect(self._id, lost=self._lost)

    def lost(self) -> None:
        self._lost = True

    def pong(self) -> None:
        if not self._waiting:
            raise AppError("unexpected_frame")
        self._waiting = False
        self._received = True

    async def _register(self) -> set[UUID]:
        if await self._renewals.client.connect(self._account, self._id):
            return {self._id}
        return set()

    async def ping_due(self) -> bool:
        # Called after a fresh session check, including on idle sockets.
        if self._pending and self._pending.done():
            self._registered = self._id in self._pending.result()
            self._pending = None
        if self._received:
            self._received = False
            # Never queue a retry for an old pong or stall the delivery loop.
            # Only a new confirmation after expiry/outage may open a lease.
            if self._pending is None:
                self._pending = (
                    self._renewals.submit(self._id)
                    if self._registered
                    else asyncio.create_task(self._register())
                )
        now = monotonic()
        if now < self._next:
            return False
        if self._waiting:
            self.lost()
            raise ResyncRequired
        self._waiting = True
        self._next = now + PING_INTERVAL
        return True

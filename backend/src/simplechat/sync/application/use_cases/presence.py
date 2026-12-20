import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic
from uuid import UUID, uuid4

from simplechat.shared.errors import AppError
from simplechat.shared.ports import Clock, UnitOfWork
from simplechat.sync.application.ports.outbound import ResyncRequired
from simplechat.sync.application.ports.outbound.presence import (
    PresencePeers,
    PresenceSignals,
    PresenceStore,
)

logger = logging.getLogger(__name__)
LEASE = timedelta(seconds=30)
PING_INTERVAL = 10


@dataclass(frozen=True, slots=True)
class PresenceSnapshot:
    server_time: datetime
    by_chat: dict[UUID, datetime | None]


@dataclass(slots=True)
class PresenceService:
    uow: UnitOfWork
    store: PresenceStore
    contacts: PresencePeers
    signals: PresenceSignals
    clock: Clock

    async def visible(self, actor: UUID) -> PresenceSnapshot:
        async with self.uow.transaction(snapshot=True):
            peers = await self.contacts.presence_peers(actor)
            now = self.clock.now()
            states = await self.store.snapshot(set(peers.values()), now - LEASE)
            return PresenceSnapshot(
                now, {chat: states[peer] for chat, peer in peers.items() if peer in states}
            )

    async def _notify(self, account: UUID) -> None:
        peers = await self.contacts.presence_peers(account)
        await self.signals.presence_changed(set(peers.values()))

    async def connect(self, account: UUID, connection: UUID) -> None:
        async with self.uow.transaction():
            now = self.clock.now()
            if await self.store.connect(account, connection, now, now - LEASE):
                await self._notify(account)

    async def renew(self, connections: set[UUID]) -> set[UUID]:
        async with self.uow.transaction():
            now = self.clock.now()
            return await self.store.renew_many(connections, now, now - LEASE)

    async def disconnect(self, account: UUID, connection: UUID, *, lost: bool) -> None:
        async with self.uow.transaction():
            now = self.clock.now()
            if await self.store.disconnect(account, connection, None if lost else now, now - LEASE):
                await self._notify(account)

    async def expire(self) -> bool:
        async with self.uow.transaction():
            expired = await self.store.expire(self.clock.now() - LEASE)
            if expired is None:
                return False
            account, changed = expired
            if changed:
                await self._notify(account)
            return True


type PresenceScope = Callable[[], AbstractAsyncContextManager[PresenceService]]


class Renewals:
    """Share one UPDATE across the pongs validated in this event loop turn."""

    def __init__(self, scope: PresenceScope) -> None:
        self.scope = scope
        self._pending: set[UUID] = set()
        self._batch: asyncio.Task[set[UUID]] | None = None
        self._running: set[asyncio.Task[set[UUID]]] = set()

    def submit(self, connection: UUID) -> asyncio.Task[set[UUID]]:
        self._pending.add(connection)
        if self._batch is None:
            self._batch = asyncio.create_task(self._flush())
            self._running.add(self._batch)
            self._batch.add_done_callback(self._running.discard)
        return self._batch

    async def _flush(self) -> set[UUID]:
        connections, self._pending = self._pending, set()
        self._batch = None
        try:
            async with self.scope() as service:
                return await service.renew(connections)
        except ResyncRequired:
            return set()


class Heartbeat:
    """One authenticated foreground socket. Only the server can start a pulse."""

    def __init__(self, renewals: Renewals) -> None:
        self._renewals = renewals
        self._id = uuid4()
        self._next = 0.0
        self._waiting = False
        self._received = False
        self._lost = False
        self._pending: asyncio.Task[set[UUID]] | None = None

    @asynccontextmanager
    async def online(self, account: UUID) -> AsyncIterator[None]:
        try:
            async with self._renewals.scope() as presence:
                await presence.connect(account, self._id)
            self._next = monotonic() + PING_INTERVAL
            yield
        finally:
            try:
                # Closing one tab cannot cancel the other tabs' confirmations.
                if self._pending:
                    await asyncio.shield(self._pending)
                async with self._renewals.scope() as presence:
                    await presence.disconnect(account, self._id, lost=self._lost)
            except Exception:
                # The lease still expires if PostgreSQL went away during close.
                logger.warning("Presence disconnect deferred to lease expiry")

    def lost(self) -> None:
        # A transport failure can arrive well after the last confirmed activity.
        self._lost = True

    def pong(self) -> None:
        if not self._waiting:
            raise AppError("unexpected_frame")
        self._waiting = False
        self._received = True

    async def ping_due(self) -> bool:
        # Called after a fresh session check, including on idle sockets.
        if self._received:
            self._pending = self._renewals.submit(self._id)
            self._received = False
        now = monotonic()
        # Never stall delivery of ordinary chat events on a heartbeat write.
        # Confirm it succeeded before the next ping, even on a busy socket.
        if self._pending and (self._pending.done() or now >= self._next):
            renewed = await asyncio.shield(self._pending)
            self._pending = None
            if self._id not in renewed:
                raise ResyncRequired
        if now < self._next:
            return False
        if self._waiting:
            self.lost()
            raise ResyncRequired
        self._waiting = True
        self._next = now + PING_INTERVAL
        return True

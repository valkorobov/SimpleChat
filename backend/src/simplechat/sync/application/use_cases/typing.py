"""Lossy, ordered typing indications. No history, retries or offline delivery."""

from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from time import monotonic, time
from uuid import UUID, uuid4

from simplechat.shared.errors import AppError
from simplechat.sync.application.ports.outbound import Grant, ResyncRequired, SocketAccess

TTL = 6


@dataclass(frozen=True, slots=True)
class Typing:
    recipient: UUID
    author: UUID
    chat_id: UUID
    membership_id: UUID
    source: UUID
    active: bool
    expires: float


class Window:
    """Bound bursts before doing any session or pair lookups."""

    def __init__(self, limit: int):
        self.times: deque[float] = deque(maxlen=limit)

    def allow(self) -> bool:
        now = monotonic()
        if len(self.times) == self.times.maxlen and now - self.times[0] < 2:
            return False
        self.times.append(now)
        return True


class TypingRelay:
    def __init__(
        self,
        access: SocketAccess,
        peer: Callable[[UUID, UUID, UUID], Awaitable[UUID | None]],
        publish: Callable[[Typing], Awaitable[None]],
        record: Callable[[str], None],
    ):
        self.access = access
        self.peer = peer
        self.publish = publish
        self.record = record
        self.listeners: dict[UUID, set[TypingConnection]] = {}
        self.limits: dict[UUID, Window] = {}

    @contextmanager
    def subscribe(self, connection: TypingConnection) -> Iterator[None]:
        account = connection.grant.account_id
        listeners = self.listeners.setdefault(account, set())
        listeners.add(connection)
        self.limits.setdefault(account, Window(24))
        try:
            yield
        finally:
            connection.ready.clear()
            listeners.remove(connection)
            if not listeners:
                del self.listeners[account]
                del self.limits[account]

    def dispatch(self, event: Typing) -> None:
        now = time()
        if event.recipient == event.author or not now < event.expires <= now + TTL + 1:
            return
        for connection in self.listeners.get(event.recipient, ()):
            if connection.ready.is_set():
                connection.offer(event)


class TypingConnection:
    """One bounded reader and writer per negotiated socket, independent of pong."""

    def __init__(self, relay: TypingRelay):
        self.relay = relay
        self.grant: Grant
        self.ready = asyncio.Event()
        self.series: Typing | None = None
        self.limit = Window(6)
        self.commands: asyncio.Queue[tuple[UUID, UUID, bool, float]] = asyncio.Queue(6)
        self.pending: OrderedDict[tuple[UUID, UUID], Typing] = OrderedDict()
        self.wake = asyncio.Event()

    def submit(self, chat: UUID, membership: UUID, active: bool) -> None:
        if not self.ready.is_set():
            raise AppError("unexpected_frame")
        if (
            self.commands.full()
            or not self.limit.allow()
            or not self.relay.limits[self.grant.account_id].allow()
        ):
            self.relay.record("limited")
            return
        self.commands.put_nowait((chat, membership, active, time() + TTL))

    async def publish(self) -> None:
        try:
            while True:
                await self._update(*await self.commands.get())
        finally:
            # Hiding a tab can close the socket before its stop command is read.
            # Only finish this socket's series, with the usual access checks.
            if self.series:
                await self._update(
                    self.series.chat_id, self.series.membership_id, False, self.series.expires
                )

    async def _update(self, chat: UUID, membership: UUID, active: bool, expires: float) -> None:
        now = time()
        if now >= expires:
            return
        series = self.series
        if series and (
            series.expires <= now or (series.chat_id, series.membership_id) != (chat, membership)
        ):
            if not active:
                return
            series = self.series = None
        if not active and not series:
            return
        author = self.grant.account_id
        try:
            async with asyncio.timeout(0.75):
                if not await self.relay.access.active(self.grant):
                    return
                peer = await self.relay.peer(author, chat, membership)
                if peer is None or peer == author or expires <= time():
                    self.relay.record("denied")
                    self.series = None
                    return
                event = Typing(
                    peer,
                    author,
                    chat,
                    membership,
                    series.source if series else uuid4(),
                    active,
                    expires,
                )
                if active:
                    self.series = event
                await self.relay.publish(event)
                if not active:
                    self.series = None
        except (TimeoutError, AppError, ResyncRequired, OSError):
            self.relay.record("unavailable")

    def offer(self, event: Typing) -> None:
        key = event.chat_id, event.source
        if key not in self.pending and len(self.pending) >= 16:
            self.pending.popitem(last=False)
            self.relay.record("overflow")
        self.pending[key] = event
        self.wake.set()

    async def deliver(self, send: Callable[[Typing], Awaitable[None]]) -> None:
        while True:
            await self.wake.wait()
            key, event = self.pending.popitem(last=False)
            if not self.pending:
                self.wake.clear()
            if event.expires <= time():
                continue
            try:
                async with asyncio.timeout(0.75):
                    if not await self.relay.access.active(self.grant):
                        continue
                    peer = await self.relay.peer(event.author, event.chat_id, event.membership_id)
            except (TimeoutError, AppError, ResyncRequired, OSError):
                self.relay.record("unavailable")
                continue
            if peer != self.grant.account_id or key in self.pending or event.expires <= time():
                self.relay.record("dropped")
                continue
            await send(event)

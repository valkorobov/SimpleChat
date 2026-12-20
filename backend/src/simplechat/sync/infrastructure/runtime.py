import asyncio
import logging
from abc import ABC, abstractmethod
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from uuid import UUID

import asyncpg
from opentelemetry import context

from simplechat.shared import telemetry
from simplechat.sync.application.ports.outbound import Changes, ResyncRequired
from simplechat.sync.domain import Change, ChatChange, PresenceChange, UserChange
from simplechat.sync.infrastructure.notifications import CHANNEL, decode

logger = logging.getLogger(__name__)


class ChangeBuffer:
    """One bounded queue per socket. Coalesce hints, never block the LISTEN callback."""

    def __init__(self) -> None:
        self._pending: OrderedDict[
            UUID | UserChange | PresenceChange, tuple[Change, str | None]
        ] = OrderedDict()
        self._parent: str | None = None
        self._ready = asyncio.Event()
        self._interrupted = False

    def put(self, change: Change, parent: str | None = None) -> None:
        if self._interrupted:
            return
        # A personal hint and a chat bearing the same UUID must never replace one another.
        key = change.chat_id if isinstance(change, ChatChange) else change
        previous = self._pending.get(key)
        if previous is not None:
            if not isinstance(change, ChatChange):
                return
            if isinstance(previous[0], ChatChange) and previous[0].seq >= change.seq:
                return
        elif len(self._pending) >= 256:
            self.interrupt()
            return
        self._pending[key] = change, parent
        self._ready.set()

    def interrupt(self) -> None:
        self._interrupted = True
        self._pending.clear()
        self._ready.set()

    async def get(self) -> Change:
        await self._ready.wait()
        if self._interrupted:
            raise ResyncRequired
        _, (change, self._parent) = self._pending.popitem(last=False)
        if not self._pending:
            self._ready.clear()
        return change

    @contextmanager
    def delivery(self) -> Iterator[None]:
        token = context.attach(telemetry.extract(self._parent))
        try:
            yield
        finally:
            context.detach(token)
            self._parent = None


class SignalHub(ABC):
    """Fan out a single subscription to local sockets. Any gap requires a fresh snapshot."""

    def __init__(self) -> None:
        self._buffers: dict[ChangeBuffer, UUID] = {}
        self._task: asyncio.Task[None] | None = None
        self._started = asyncio.Event()
        self._available = False

    async def start(self) -> None:
        if self._task is None:
            self._started.clear()
            self._task = asyncio.create_task(self._listen(), name="simplechat-listen")
        await self._started.wait()

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    @contextmanager
    def subscribe(self, account_id: UUID) -> Iterator[Changes]:
        if not self._available:
            raise ResyncRequired
        buffer = ChangeBuffer()
        self._buffers[buffer] = account_id
        telemetry.metrics.connections.add(1)
        try:
            yield buffer
        finally:
            del self._buffers[buffer]
            telemetry.metrics.connections.add(-1)

    def _dispatch(self, payload: str) -> None:
        try:
            change = decode(payload)
        except ValueError:
            logger.warning("Ignoring malformed change signal")
            return
        parent = telemetry.parent()
        for buffer, account_id in self._buffers.items():
            # Unrelated activity must not even fill another account's bounded queue.
            if not isinstance(change, ChatChange) and change.account_id != account_id:
                continue
            buffer.put(change, parent)

    def _interrupt(self) -> None:
        self._available = False
        self._started.set()
        for buffer in self._buffers:
            buffer.interrupt()

    @abstractmethod
    async def _listen(self) -> None: ...


class SyncRuntime(SignalHub):
    """A single dedicated asyncpg LISTEN connection per API process."""

    def __init__(self, dsn: str) -> None:
        super().__init__()
        self._dsn = dsn.replace("postgresql+asyncpg://", "postgresql://", 1)

    def _notify(self, connection: object, pid: int, channel: str, payload: str) -> None:
        self._dispatch(payload)

    @staticmethod
    def _on_disconnect(disconnected: asyncio.Event) -> Callable[[object], None]:
        return lambda _: disconnected.set()

    async def _listen(self) -> None:
        delay = 1
        while True:
            connection = None
            try:
                disconnected = asyncio.Event()
                connection = await asyncpg.connect(self._dsn, timeout=5, command_timeout=5)
                connection.add_termination_listener(self._on_disconnect(disconnected))
                await connection.add_listener(CHANNEL, self._notify)
                self._available = True
                self._started.set()
                delay = 1
                await disconnected.wait()
            except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError, ValueError):
                logger.warning("Chat notifications unavailable, retrying in %s s", delay)
            finally:
                # A LISTEN gap requires the same full resync as a dropped socket.
                self._interrupt()
                if connection is not None:
                    connection.terminate()
            await asyncio.sleep(delay)
            delay = min(30, delay * 2)

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from uuid import UUID

import asyncpg

from simplechat.sync.application.ports.outbound import Changes, ResyncRequired
from simplechat.sync.domain import Change, ChatChange, UserChange
from simplechat.sync.infrastructure.notifications import CHANNEL, decode

logger = logging.getLogger(__name__)


class ChangeBuffer:
    """One bounded queue per socket. Coalesce hints, never block the LISTEN callback."""

    def __init__(self) -> None:
        self._pending: OrderedDict[UUID | UserChange, Change] = OrderedDict()
        self._ready = asyncio.Event()
        self._interrupted = False

    def put(self, change: Change) -> None:
        if self._interrupted:
            return
        # A personal hint and a chat bearing the same UUID must never replace one another.
        key = change if isinstance(change, UserChange) else change.chat_id
        previous = self._pending.get(key)
        if previous is not None:
            if isinstance(change, UserChange):
                return
            if isinstance(previous, ChatChange) and previous.seq >= change.seq:
                return
        elif len(self._pending) >= 256:
            self.interrupt()
            return
        self._pending[key] = change
        self._ready.set()

    def interrupt(self) -> None:
        self._interrupted = True
        self._pending.clear()
        self._ready.set()

    async def get(self) -> Change:
        await self._ready.wait()
        if self._interrupted:
            raise ResyncRequired
        _, change = self._pending.popitem(last=False)
        if not self._pending:
            self._ready.clear()
        return change


class SyncRuntime:
    """A single dedicated asyncpg LISTEN connection per API process."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn.replace("postgresql+asyncpg://", "postgresql://", 1)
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
        try:
            yield buffer
        finally:
            del self._buffers[buffer]

    def _notify(self, connection: object, pid: int, channel: str, payload: str) -> None:
        try:
            change = decode(payload)
        except ValueError:
            logger.warning("Ignoring malformed change signal")
            return
        for buffer, account_id in self._buffers.items():
            # Unrelated activity must not even fill another account's bounded queue.
            if isinstance(change, UserChange) and change.account_id != account_id:
                continue
            buffer.put(change)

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
                self._available = False
                self._started.set()
                for buffer in self._buffers:
                    buffer.interrupt()
                if connection is not None:
                    connection.terminate()
            await asyncio.sleep(delay)
            delay = min(30, delay * 2)

import asyncio
import logging
from abc import ABC, abstractmethod
from collections.abc import Coroutine
from dataclasses import dataclass, field
from uuid import UUID

from simplechat.sync.application.ports.outbound import Grant, ResyncRequired

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class BatchedAccess(ABC):
    """Share in-flight authorization batches, never cache a permission across signals."""

    _active: dict[Grant, list[asyncio.Future[bool]]] = field(default_factory=dict, init=False)
    _members: dict[UUID, list[tuple[UUID, asyncio.Future[bool]]]] = field(
        default_factory=dict, init=False
    )
    _tasks: set[asyncio.Task[None]] = field(default_factory=set, init=False)

    def _schedule(self, job: Coroutine[object, object, None]) -> None:
        task = asyncio.create_task(job)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @abstractmethod
    async def _valid(self, session_ids: set[UUID]) -> set[tuple[UUID, UUID, int]]: ...

    @abstractmethod
    async def _readers(self, chat_id: UUID) -> set[UUID]: ...

    # Only share a query with waiters already queued when the query starts.
    # A later signal always checks revocation and membership against fresh data.
    async def active(self, grant: Grant) -> bool:
        future = asyncio.get_running_loop().create_future()
        schedule = not self._active
        self._active.setdefault(grant, []).append(future)
        if schedule:
            self._schedule(self._check_active())
        return bool(await future)

    async def _check_active(self) -> None:
        batch, self._active = self._active, {}
        try:
            valid = await self._valid({g.session_id for g in batch})
        except (Exception, asyncio.CancelledError):
            logger.warning("Session checks interrupted, requesting WebSocket resync")
            for waiters in batch.values():
                for waiter in waiters:
                    if not waiter.done():
                        waiter.set_exception(ResyncRequired())
            return
        for grant, waiters in batch.items():
            allowed = (grant.account_id, grant.session_id, grant.generation) in valid
            for waiter in waiters:
                if not waiter.done():
                    waiter.set_result(allowed)

    async def member(self, grant: Grant, chat_id: UUID) -> bool:
        future = asyncio.get_running_loop().create_future()
        schedule = chat_id not in self._members
        self._members.setdefault(chat_id, []).append((grant.account_id, future))
        if schedule:
            self._schedule(self._check_readers(chat_id))
        return bool(await future)

    async def _check_readers(self, chat_id: UUID) -> None:
        batch = self._members.pop(chat_id)
        try:
            readers = await self._readers(chat_id)
        except (Exception, asyncio.CancelledError):
            logger.warning("Membership checks interrupted, requesting WebSocket resync")
            for _, waiter in batch:
                if not waiter.done():
                    waiter.set_exception(ResyncRequired())
            return
        for uid, waiter in batch:
            if not waiter.done():
                waiter.set_result(uid in readers)

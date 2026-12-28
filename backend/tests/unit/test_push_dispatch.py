"""A single idle waiter per channel, with no leases ahead of available senders."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from simplechat.notifications.application.web import WebPolicy
from simplechat.notifications.infrastructure import worker
from simplechat.shared import telemetry


@pytest.mark.parametrize(("channel", "slots"), [("apns", 4), ("web", 2)])
async def test_commit_racing_empty_claim_unblocks_all_free_senders(monkeypatch, channel, slots):
    sender = SimpleNamespace(close=AsyncMock(), send=AsyncMock())
    if channel == "web":
        sender.policy = WebPolicy()
    ready = asyncio.Event()
    querying = asyncio.Event()
    finish_query = asyncio.Event()
    requests = asyncio.Queue()
    queries = []
    wakes = Mock()

    async def claim(database, target):
        queries.append(target)
        if len(queries) == 1:
            querying.set()
            await finish_query.wait()
            return None
        return worker.Lease(uuid4(), uuid4(), uuid4(), 1, channel=target)

    async def deliver(database, sender, key, lease, access):
        requests.put_nowait(lease)
        await asyncio.Event().wait()

    monkeypatch.setattr(worker, "claim", claim)
    monkeypatch.setattr(worker, "deliver", deliver)
    monkeypatch.setattr(telemetry.metrics, "queue_wakes", wakes)
    task = asyncio.create_task(worker.worker(None, sender, None, None, ready))
    try:
        async with asyncio.timeout(3):
            await querying.wait()
            assert queries == [channel]
            ready.set()  # A local transaction has committed after the SELECT snapshot.
            finish_query.set()
            active = [await requests.get() for _ in range(slots)]
            assert len({lease.job_id for lease in active}) == slots
            assert queries == [channel] * (1 + slots)
            wakes.add.assert_called_once_with(1, {"queue": channel, "source": "signal"})
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    sender.close.assert_awaited_once()


async def test_other_replica_can_enqueue_without_a_local_signal(monkeypatch):
    sender = SimpleNamespace(close=AsyncMock(), send=AsyncMock())
    lease = worker.Lease(uuid4(), uuid4(), uuid4(), 1, channel="apns")
    claim = AsyncMock(side_effect=[None, lease])
    wakes = Mock()
    received = asyncio.Event()

    async def deliver(database, sender, key, job, access):
        assert job is lease
        received.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(worker, "claim", claim)
    monkeypatch.setattr(worker, "deliver", deliver)
    monkeypatch.setattr(telemetry.metrics, "queue_wakes", wakes)
    async with asyncio.timeout(4), asyncio.TaskGroup() as tasks:
        task = tasks.create_task(
            worker._run(None, sender, None, None, asyncio.Lock(), asyncio.Event())
        )
        await received.wait()
        task.cancel()
    assert claim.await_count == 2
    wakes.add.assert_called_once_with(1, {"queue": "apns", "source": "timer"})

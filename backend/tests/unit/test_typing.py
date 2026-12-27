import asyncio
from contextlib import suppress
from time import time
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from simplechat.shared.errors import AppError
from simplechat.sync.application.ports.outbound import Grant
from simplechat.sync.application.use_cases.typing import Typing, TypingConnection, TypingRelay


def setup_connection():
    grant = Grant(uuid4(), uuid4(), 1)
    relay = TypingRelay(AsyncMock(), AsyncMock(), AsyncMock(), Mock())
    conn = TypingConnection(relay)
    conn.grant = grant
    return relay, conn


def indication(conn):
    return Typing(conn.grant.account_id, uuid4(), uuid4(), uuid4(), uuid4(), True, time() + 6)


def test_separate_bounded_buffers_and_limits_before_authorization():
    relay, conn = setup_connection()
    event = indication(conn)
    with relay.subscribe(conn):
        with pytest.raises(AppError):
            conn.submit(event.chat_id, event.membership_id, True)
        relay.dispatch(event)
        assert not conn.pending
        conn.ready.set()
        for _ in range(50):
            conn.submit(event.chat_id, event.membership_id, True)
            relay.dispatch(indication(conn))
        assert conn.commands.qsize() == 6 and len(conn.pending) == 16
        relay.access.active.assert_not_called()
        relay.peer.assert_not_called()
    assert not relay.listeners and not relay.limits


async def test_delivery_rechecks_and_skips_stale_or_superseded_signals():
    from dataclasses import replace

    relay, conn = setup_connection()
    event = indication(conn)
    relay.access.active.return_value = True
    entered = asyncio.Event()
    release = asyncio.Event()
    delivered = asyncio.Queue()

    async def lookup(*args):
        entered.set()
        await release.wait()
        return conn.grant.account_id

    relay.peer.side_effect = lookup
    with relay.subscribe(conn):
        conn.ready.set()
        task = asyncio.create_task(conn.deliver(delivered.put))
        try:
            async with asyncio.timeout(2):
                relay.dispatch(replace(event, expires=time() - 1))
                assert not conn.pending
                relay.dispatch(event)
                await entered.wait()
                stop = replace(event, active=False)
                relay.dispatch(stop)
                release.set()
                assert await delivered.get() == stop
                relay.peer.side_effect = [None, AppError("unavailable", 503), conn.grant.account_id]
                relay.access.active.side_effect = [False, True, True, True]
                for _ in range(3):
                    relay.dispatch(indication(conn))
                final = indication(conn)
                relay.dispatch(final)
                assert await delivered.get() == final
                assert delivered.empty()
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

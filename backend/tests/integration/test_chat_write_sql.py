"""Measure fresh text submissions against an isolated Chat schema."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from statistics import median
from time import process_time
from uuid import uuid4

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from simplechat.bootstrap.services import Services
from simplechat.bootstrap.transport import Outbox, _outbox_wakeup
from simplechat.conversations.domain import DirectPair
from simplechat.conversations.infrastructure.persistence.repository import (
    SqlConversationRepository,
    lock_pair,
)
from simplechat.messaging.application.ports.inbound import SendMessage
from simplechat.shared.errors import AppError

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("conflict", ["pair", "key"])
async def test_queued_send_observes_committed_block_or_submission(cluster, engine, conflict):
    pair, other = DirectPair.between(uuid4(), uuid4()), uuid4()
    factory = cluster.database("chat")
    config = cluster.config("chat")
    async with factory.begin() as session:
        chats = SqlConversationRepository(session)
        first = await chats.open_direct(
            pair, pair.first, uuid4(), uuid4(), uuid4(), datetime.now(UTC)
        )
        second = await chats.open_direct(
            DirectPair.between(pair.first, other),
            pair.first,
            uuid4(),
            uuid4(),
            uuid4(),
            datetime.now(UTC),
        )
    command = SendMessage(pair.first, first.chat_id, first.membership_id, uuid4(), "message")

    async def send():
        async with factory() as session:
            with pytest.raises(AppError) as error:
                await Services(session, config).messaging.send(command)
            return error.value

    # Confirm the wait at PostgreSQL before committing the competing transaction.
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        async with engine.begin() as conn:
            async with AsyncSession(conn) as writer:
                if conflict == "pair":
                    await lock_pair(writer, pair)
                    await writer.execute(
                        text(
                            "INSERT INTO user_blocks(blocker_id, blocked_id, created_at) VALUES (:peer, :actor, now())"
                        ),
                        {"peer": pair.second, "actor": pair.first},
                    )
                else:
                    prior = replace(
                        command, chat_id=second.chat_id, membership_id=second.membership_id
                    )
                    assert (await Services(writer, config).messaging.send(prior)).created
                queued = tasks.create_task(send())
                blocked = text("""
                    SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted AND locktype = 'advisory'
                                   AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))
                """)
                while not await conn.scalar(blocked):
                    assert not queued.done()
                    await asyncio.sleep(0.01)
                if conflict == "pair":
                    await writer.commit()
    error = queued.result()
    expected = ("blocked", 403) if conflict == "pair" else ("idempotency_conflict", 409)
    assert (error.code, error.status) == expected
    async with engine.connect() as conn:
        assert (
            await conn.scalar(
                text("SELECT last_event_seq FROM chats WHERE id = :id"), {"id": first.chat_id}
            )
            == 0
        )
        assert await conn.scalar(text("SELECT count(*) FROM messages")) == int(conflict == "key")


async def test_chat_send_sql_and_replay(cluster, engine, record_property):
    pair = DirectPair.between(uuid4(), uuid4())
    chat, author, peer = uuid4(), uuid4(), uuid4()
    factory = cluster.database("chat")
    config = cluster.config("chat")
    async with factory.begin() as session:
        await SqlConversationRepository(session).open_direct(
            pair, pair.first, chat, author, peer, datetime.now(UTC)
        )
        await session.execute(text("UPDATE memberships SET hidden=true"))
    command = SendMessage(pair.first, chat, author, uuid4(), "message")
    wakeup = _outbox_wakeup(factory)
    async with factory() as session:
        result = await Services(session, config).messaging.send(command)
    assert result.created and result.message.created_seq == 1 and wakeup.is_set()
    wakeup.clear()
    async with factory() as session:
        retry = await Services(session, config).messaging.send(command)
    assert not retry.created and retry.message == result.message and not wakeup.is_set()
    async with factory() as session:
        assert not await session.scalar(text("SELECT bool_or(hidden) FROM memberships"))
        hints = (await session.scalars(select(Outbox).order_by(Outbox.id))).all()
        assert [(h.kind, h.key) for h in hints] == [
            ("push.message", pair.second),
            ("chat.changed", chat),
        ]
        assert hints[1].payload == {
            "kind": "message.created",
            "seq": 1,
            "entity_id": str(result.message.message_id),
        }

    cpu = []
    for _ in range(40):
        start = process_time()
        async with factory() as session:
            await Services(session, config).messaging.send(
                replace(command, client_message_id=uuid4())
            )
        cpu.append(process_time() - start)
    record_property("send_cpu_ms", round(median(cpu) * 1000, 3))

    statements = []

    def capture(conn, cursor, statement, params, context, many):
        statements.append((statement, params, context.cache_hit.name))

    # Roll back the instrumented write, then replay exactly its SQL with EXPLAIN.
    async with engine.connect() as conn:
        await conn.begin()
        event.listen(conn.sync_connection, "before_cursor_execute", capture)
        async with AsyncSession(conn) as session:
            await Services(session, config).messaging.send(
                replace(command, client_message_id=uuid4())
            )
        event.remove(conn.sync_connection, "before_cursor_execute", capture)
        await conn.rollback()

        # Fail on a return to per-send compilation or extra round trips, never on timing.
        record_property("send_queries", len(statements))
        assert 0 < len(statements) <= 8
        assert all(hit == "CACHE_HIT" for _, _, hit in statements)
        for i, (sql, params, _) in enumerate(statements):
            cursor = await conn.exec_driver_sql(
                "EXPLAIN (ANALYZE, BUFFERS, WAL, FORMAT JSON) " + sql, params
            )
            value = cursor.scalar_one()
            [analysis] = json.loads(value) if isinstance(value, str) else value
            plan = analysis["Plan"]
            record_property(f"sql_{i}_ms", analysis["Execution Time"])
            record_property(
                f"sql_{i}_blocks", plan["Shared Hit Blocks"] + plan["Shared Read Blocks"]
            )
            record_property(f"sql_{i}_wal", plan["WAL Bytes"])
            for trigger in analysis.get("Triggers", []):
                if trigger["Trigger Name"] == "schedule_new_message":
                    record_property("push_trigger_ms", trigger["Time"])
        await conn.rollback()

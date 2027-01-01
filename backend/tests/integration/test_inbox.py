"""Inbox cache under delayed replies, storage errors, membership changes and long backlogs."""

import asyncio
import json
from contextlib import nullcontext
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import TypeAdapter
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

from simplechat.bootstrap import inbox
from simplechat.bootstrap.services import Services
from simplechat.conversations.api.http import ChatResponse
from simplechat.conversations.application.ports.inbound import ChatSnapshot
from simplechat.messaging.infrastructure.persistence.repository import SqlMessageStore
from tests.integration import test_api
from tests.integration.test_api import open_direct, send_for_read
from tests.integration.test_groups import account, group, items, join, membership

pytestmark = pytest.mark.integration
api = test_api.api
admin = test_api.admin
users = test_api.users


async def test_mixed_counter_hits_match_legacy_list_on_one_sql_snapshot(
    app, api, users, cluster, monkeypatch
):
    alice, boris = users
    owner = await group(api, alice)
    await join(api, alice, owner, boris)
    await send_for_read(api, alice, owner)
    peer = await open_direct(api, alice, boris)
    await send_for_read(api, alice, peer)
    actor = UUID(account(boris))
    await items(api, boris)
    await send_for_read(api, alice, peer)  # Only the group count can be reused.
    wire = TypeAdapter(ChatSnapshot)
    async with cluster.database("chat")() as session:
        chats = Services(session, cluster.config("chat")).conversations
        # Fetch the security preview once before opening the comparison snapshot.
        system = await chats.system.preview(actor)
        chats.system = Mock(preview=AsyncMock(return_value=system))
        async with chats.uow.transaction(snapshot=True):
            # Both reads must run on the very same connection and repeatable read.
            chats.uow = Mock(transaction=Mock(return_value=nullcontext()))
            expected = await chats.chat_list(actor)
            assert len(expected.items) == 2
            post = app.inbox_rpc.post

            async def local_snapshot(service, path, request):
                if path != inbox.PATH:
                    return await post(service, path, request)
                query = inbox.SnapshotRequest.model_validate(await request.json())
                assert query.account_id == actor and len(query.known) == 2
                snapshot = await chats.snapshot(query.account_id, query.known)
                group_id = UUID(owner["chat_id"])
                assert snapshot.reuse == tuple(
                    item.membership_id for item in expected.items if item.chat_id == group_id
                )
                return httpx.Response(200, json=wire.dump_python(snapshot, mode="json"))

            monkeypatch.setattr(app.inbox_rpc, "post", local_snapshot)
            actual = await items(api, boris)
            assert [ChatResponse.model_validate(row) for row in actual] == [
                ChatResponse.from_item(item) for item in expected.items
            ]


async def cached_counts(cluster, actor):
    query = text("SELECT membership_id, unread_count FROM inbox_counts WHERE account_id=:actor")
    async with cluster.engines["inbox"].connect() as conn:
        return dict((await conn.execute(query, {"actor": actor})).all())


async def test_cache_isolation_and_overlapping_snapshots(app, api, users, cluster, monkeypatch):
    alice, bob = users
    chat = await open_direct(api, alice, bob)
    await send_for_read(api, alice, chat)
    [first] = await items(api, bob)
    mid = UUID(first["membership_id"])
    assert await cached_counts(cluster, UUID(account(bob))) == {mid: 1}
    assert not await cached_counts(cluster, UUID(account(alice)))

    # Hold a snapshot between Chat's read and the Go cache update. A slow earlier
    # page must not overwrite the newer page committed by the second request.
    post = app.inbox_rpc.post
    waiting, release = asyncio.Event(), asyncio.Event()

    async def delay(service, path, request):
        result = await post(service, path, request)
        if path == inbox.PATH and not waiting.is_set():
            waiting.set()
            await release.wait()
        return result

    monkeypatch.setattr(app.inbox_rpc, "post", delay)
    await send_for_read(api, alice, chat)
    async with asyncio.timeout(6), asyncio.TaskGroup() as tasks:
        stale = tasks.create_task(items(api, bob))
        try:
            await waiting.wait()
            await send_for_read(api, alice, chat)
            [current] = await items(api, bob)
            assert current["unread_count"] == 3
        finally:
            release.set()
    assert stale.result()[0]["unread_count"] == 2
    assert await cached_counts(cluster, UUID(account(bob))) == {mid: 3}


async def test_current_membership_and_cache_outage_without_broker(
    app, api, users, cluster, monkeypatch
):
    alice, boris = users
    owner = await group(api, alice)
    old = await join(api, alice, owner, boris)
    await send_for_read(api, alice, owner)
    actor = UUID(account(boris))
    post = app.inbox_rpc.post
    replies = []

    async def observe(service, path, body):
        result = await post(service, path, body)
        if path == inbox.PATH:
            replies.append(result.json())
        return result

    async def paused(cluster):
        pass

    monkeypatch.setattr(app.inbox_rpc, "post", observe)
    monkeypatch.setattr(app.broker, "drain", paused)
    [first] = await items(api, boris)
    assert first["unread_count"] == 1 and not replies[-1]["reuse"]
    assert await items(api, boris) == [first]
    assert replies[-1]["reuse"] == [old["membership_id"]]
    assert await cached_counts(cluster, actor) == {UUID(old["membership_id"]): 1}

    removed = await api.delete(
        f"chats/{owner['chat_id']}/members/{account(boris)}", headers=membership(alice, owner)
    )
    assert removed.is_success
    assert await items(api, boris) == [] and not await cached_counts(cluster, actor)
    new = await join(api, alice, owner, boris)
    [row] = await items(api, boris)
    assert row["membership_id"] == new["membership_id"] != old["membership_id"]
    assert not row["unread_count"] and not replies[-1]["reuse"]

    # Rename only the disposable test database's cache table to force a real SQL error.
    engine = cluster.engines["inbox"]
    async with engine.begin() as conn:
        await conn.exec_driver_sql("ALTER TABLE inbox_counts RENAME TO unavailable_counts")
    try:
        await send_for_read(api, alice, owner)
        [fresh] = await items(api, boris)
        assert fresh["unread_count"] == 1 and not replies[-1]["reuse"]
    finally:
        async with engine.begin() as conn:
            await conn.exec_driver_sql("ALTER TABLE unavailable_counts RENAME TO inbox_counts")
    assert await items(api, boris) == [fresh]


async def test_query_plan_for_200_backlogs(engine, record_property):
    # No memberships means no push fan-out. Only the preview query is measured here.
    reader, author = uuid4(), uuid4()
    async with engine.begin() as conn:
        rooms = (
            (
                await conn.execute(
                    text("""
            INSERT INTO chats(id, kind, created_at, last_event_seq)
            SELECT gen_random_uuid(), 'group', now(), 100 FROM generate_series(1, 200)
            RETURNING id
        """)
                )
            )
            .scalars()
            .all()
        )
        await conn.execute(
            text("""
            INSERT INTO messages(
                id, chat_id, sender_id, client_message_id, submission_digest, kind, text,
                created_seq, updated_seq, content_version, created_at
            )
            SELECT gen_random_uuid(), id, :author, gen_random_uuid(), :digest, 'text', 'item',
                   seq, seq, 1, now()
            FROM chats CROSS JOIN generate_series(1, 100) seq
        """),
            {"author": author, "digest": bytes(32)},
        )
        await conn.exec_driver_sql("ANALYZE messages")

    captured = []

    def sql(conn, cursor, statement, parameters, context, many):
        if "JOIN LATERAL" in statement and statement.startswith("SELECT"):
            captured.append((statement, parameters))

    async with AsyncSession(engine) as session, session.begin():
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        store = SqlMessageStore(session)
        conn = await session.connection()
        event.listen(conn.sync_connection, "before_cursor_execute", sql)
        costs = []
        for include in (True, False):
            rows = await store.previews(reader, dict.fromkeys(rooms, 0), include_unread=include)
            assert len(rows) == 200 and all(row.created_seq == 100 for row in rows.values())
            assert all(row.unread_count == (100 if include else 0) for row in rows.values())
            statement, params = captured.pop()
            result = await conn.exec_driver_sql(
                "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + statement, params
            )
            plan = result.scalar_one()
            if isinstance(plan, str):
                plan = json.loads(plan)
            [analysis] = plan
            label = "preview_and_unread" if include else "preview_only"
            record_property(label + "_ms", analysis["Execution Time"])
            cost = analysis["Plan"]["Shared Hit Blocks"] + analysis["Plan"]["Shared Read Blocks"]
            costs.append(cost)
            record_property(label + "_blocks", cost)
        # Compare work, not wall-clock timing, on precisely the same snapshot.
        assert costs[0] > costs[1]

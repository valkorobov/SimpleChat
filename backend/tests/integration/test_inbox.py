"""Inbox cache under delayed replies, storage errors, membership changes and long backlogs."""

import asyncio
import json
from contextlib import nullcontext
from dataclasses import replace
from unittest.mock import AsyncMock, Mock, create_autospec
from uuid import UUID, uuid4

import pytest
from pydantic import TypeAdapter
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

from simplechat.bootstrap import inbox, transport
from simplechat.bootstrap.services import Services
from simplechat.conversations.application.ports.inbound import ChatSnapshot
from simplechat.inbox.application import Cache, Count
from simplechat.inbox.infrastructure import cache as storage
from simplechat.messaging.infrastructure.persistence.repository import SqlMessageStore
from tests.integration import test_api
from tests.integration.test_api import open_direct, send_for_read
from tests.integration.test_groups import account, group, items, join, membership

pytestmark = pytest.mark.integration
api = test_api.api
admin = test_api.admin
users = test_api.users


async def test_mixed_counter_hits_match_legacy_list_on_one_sql_snapshot(
    api, users, cluster, monkeypatch
):
    alice, boris = users
    owner = await group(api, alice)
    await join(api, alice, owner, boris)
    await send_for_read(api, alice, owner)
    peer = await open_direct(api, alice, boris)
    await send_for_read(api, alice, peer)
    actor = UUID(account(boris))
    cache = create_autospec(Cache, instance=True)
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
            known = {
                item.membership_id: Count(
                    item.chat_id,
                    item.membership_id,
                    item.last_event_seq,
                    item.last_read_seq,
                    item.unread_count,
                )
                for item in expected.items
            }
            stale, hit = known
            known[stale] = replace(
                known[stale], last_event_seq=known[stale].last_event_seq - 1, unread_count=0
            )
            cache.read.return_value = known

            async def local_snapshot(service, path, body):
                assert (service, path) == ("chat", inbox.PATH)
                query = inbox.SnapshotRequest.model_validate(body)
                snapshot = await chats.snapshot(query.account_id, query.known)
                assert snapshot.reuse == (hit,)
                return wire.dump_python(snapshot, mode="json")

            monkeypatch.setattr(transport, "post", local_snapshot)
            actual = await inbox.InboxService(cache, chats.system).chat_list(actor)
            assert actual == expected


async def test_cache_isolation_and_overlapping_snapshots(cluster, monkeypatch):
    cache = storage.SqlCache(cluster.database("inbox"))
    owner, chat, mid = uuid4(), uuid4(), uuid4()
    initial = Count(chat, mid, 5, 0, 3)
    old = {mid: initial}
    await cache.update(owner, {}, old)
    assert await cache.read(owner) == old and not await cache.read(uuid4())

    # A previous request saw the same participation but an earlier read cursor.
    first = {mid: replace(initial, last_read_seq=2, unread_count=2)}
    second = {mid: replace(initial, last_event_seq=6, last_read_seq=5, unread_count=1)}
    await asyncio.gather(cache.update(owner, old, second), cache.update(owner, old, first))
    assert await cache.read(owner) == second
    await cache.update(owner, old, {})  # A late deletion cannot erase the new version.
    assert await cache.read(owner) == second

    joined = uuid4()
    current = {joined: Count(chat, joined, 8, 6, 0)}
    await cache.update(owner, second, current)
    await cache.update(owner, second, {})
    assert await cache.read(owner) == current

    async with cluster.engines["inbox"].begin() as conn:
        await conn.execute(text("UPDATE inbox_counts SET cached_at = now() - interval '2 days'"))
    assert not await cache.read(owner)
    await cache.update(owner, {}, old)
    monkeypatch.setattr(storage, "MAX_ROWS", 0)
    await cache.prune()
    async with cluster.engines["inbox"].connect() as conn:
        assert await conn.scalar(text("SELECT count(*) FROM inbox_counts")) == 0


async def test_current_membership_and_cache_outage_without_broker(
    app, api, users, cluster, monkeypatch
):
    alice, boris = users
    owner = await group(api, alice)
    old = await join(api, alice, owner, boris)
    await send_for_read(api, alice, owner)
    actor = UUID(account(boris))
    cache = storage.SqlCache(cluster.database("inbox"))
    post = transport.post
    replies = []

    async def observe(service, path, body):
        result = await post(service, path, body)
        if path == inbox.PATH:
            replies.append(result)
        return result

    async def paused(cluster):
        pass

    monkeypatch.setattr(transport, "post", observe)
    monkeypatch.setattr(app.broker, "drain", paused)
    [first] = await items(api, boris)
    assert first["unread_count"] == 1 and not replies[-1]["reuse"]
    assert await items(api, boris) == [first]
    assert replies[-1]["reuse"] == [old["membership_id"]]
    assert (await cache.read(actor))[UUID(old["membership_id"])].unread_count == 1

    removed = await api.delete(
        f"chats/{owner['chat_id']}/members/{account(boris)}", headers=membership(alice, owner)
    )
    assert removed.is_success
    assert await items(api, boris) == [] and not await cache.read(actor)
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

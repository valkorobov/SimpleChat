"""Measure work on 200 direct dialogs, comparing both readers on one SQL snapshot."""

import json
from contextlib import nullcontext
from dataclasses import replace
from statistics import median
from time import process_time
from unittest.mock import Mock, patch
from uuid import UUID

import pytest
from pydantic import TypeAdapter
from sqlalchemy import event, text

from simplechat.bootstrap.services import Services
from simplechat.conversations.application.ports.inbound import ChatSnapshotV2, chat_item

pytestmark = pytest.mark.integration
# Smaller than any v4 UUID, so every pair stores the reader first.
READER = UUID(int=1)
WIRE = TypeAdapter(ChatSnapshotV2)


async def _seed(conn):
    await conn.exec_driver_sql("""
        INSERT INTO chats(id, kind, created_at, last_event_seq)
        SELECT gen_random_uuid(), 'direct', now(), 25 FROM generate_series(1, 200)
    """)
    await conn.execute(
        text("""
            INSERT INTO direct_chats(chat_id, first_account_id, second_account_id)
            SELECT id, :reader, gen_random_uuid() FROM chats
        """),
        {"reader": READER},
    )
    await conn.exec_driver_sql("""
        INSERT INTO chat_profiles(account_id, username, display_name, updated_at, profile_version)
        SELECT second_account_id, 'user' || row_number() OVER (), 'Peer', now(), 1
        FROM direct_chats
    """)
    # Seed messages before the two memberships to avoid enqueueing historical pushes.
    await conn.execute(
        text("""
            INSERT INTO messages(
                id, chat_id, sender_id, client_message_id, submission_digest, kind, text,
                created_seq, updated_seq, content_version, created_at
            )
            SELECT gen_random_uuid(), chat_id,
                   CASE WHEN seq = 1 THEN first_account_id ELSE second_account_id END,
                   gen_random_uuid(), :digest, 'text', 'item ' || seq, seq, seq, 1, now()
            FROM direct_chats CROSS JOIN generate_series(1, 25) seq
        """),
        {"digest": bytes(32)},
    )
    await conn.exec_driver_sql("""
        INSERT INTO memberships(id, chat_id, account_id, opened_at)
        SELECT gen_random_uuid(), chat_id, first_account_id, now() FROM direct_chats
        UNION ALL
        SELECT gen_random_uuid(), chat_id, second_account_id, now() FROM direct_chats
    """)
    await conn.exec_driver_sql("ANALYZE messages")
    await conn.exec_driver_sql("ANALYZE memberships")


async def _change(conn, changed):
    if changed == 0:
        # Receipt and profile updates leave both counters unchanged.
        await conn.exec_driver_sql("""
            INSERT INTO read_receipts(chat_id, sender_id, spans)
            SELECT chat_id, first_account_id, '{[0,1)}'::int8multirange FROM direct_chats
        """)
        await conn.exec_driver_sql("""
            UPDATE chat_profiles SET display_name = 'Updated', profile_version = 2
        """)
        return
    await conn.execute(
        text("""
            WITH updated AS (
                UPDATE chats SET last_event_seq = last_event_seq + 1
                WHERE id IN (SELECT id FROM chats ORDER BY id LIMIT :changed)
                RETURNING id, last_event_seq
            )
            INSERT INTO messages(
                id, chat_id, sender_id, client_message_id, submission_digest, kind, text,
                created_seq, updated_seq, content_version, created_at
            )
            SELECT gen_random_uuid(), u.id, d.second_account_id, gen_random_uuid(), :digest,
                   'text', 'item ' || u.last_event_seq, u.last_event_seq, u.last_event_seq, 1, now()
            FROM updated u JOIN direct_chats d ON d.chat_id = u.id
        """),
        {"changed": changed, "digest": bytes(32)},
    )


async def _measure(conn, statements, label, record_property):
    # Compare row counts, never elapsed times or planner choices, in CI.
    rows = {"entries": 0, "previews": 0, "counters": 0}
    for sql, params in statements:
        result = await conn.exec_driver_sql(
            "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, params
        )
        value = result.scalar_one()
        [analysis] = json.loads(value) if isinstance(value, str) else value
        plan = analysis["Plan"]
        if "JOIN LATERAL" in sql:
            rows["previews"] += plan["Actual Rows"]
            kind = "preview"
            if "count(*)" in sql:
                rows["counters"] += plan["Actual Rows"]
                kind = "preview_and_count"
        elif "FROM chat_profiles" in sql:
            kind = "profiles"
            assert plan["Actual Rows"] == 200
        elif "FROM media_assets" in sql:
            kind = "avatars"
        else:
            rows["entries"] += plan["Actual Rows"]
            kind = "entries"
        key = f"{label}_{kind}"
        record_property(key + "_ms", analysis["Execution Time"])
        record_property(key + "_blocks", plan["Shared Hit Blocks"] + plan["Shared Read Blocks"])
    record_property(label + "_queries", len(statements))
    for kind, count in rows.items():
        record_property(f"{label}_{kind}_rows", count)
    return rows


async def _compare_v1_queries(service, known, record_property):
    # Keep both the card builder and the v1 response format constant. Measure
    # process CPU separately from PostgreSQL, alternating the order each time.
    repository = type(service.repository)
    samples = {"orm": [], "columns": []}
    for step in range(45):
        pages = []
        for name in reversed(samples) if step % 2 else samples:
            method = repository.entries if name == "orm" else repository.snapshot_entries
            with patch.object(repository, "entries", method):
                start = process_time()
                pages.append(await service.snapshot(READER, known))
                elapsed = process_time() - start
            if step >= 5:
                samples[name].append(elapsed)
        assert pages[0] == pages[1]
    for name, times in samples.items():
        record_property(f"v1_{name}_cpu_ms", round(median(times) * 1000, 3))


async def test_chat_snapshot_v2_sql_work_and_parity(cluster, engine, record_property):
    async with engine.begin() as conn:
        await _seed(conn)

    previous = {}

    def capture(conn, cursor, statement, params, context, many):
        if statement.startswith("SELECT") and any(
            name in statement
            for name in (
                "JOIN direct_chats",
                "JOIN LATERAL",
                "FROM chat_profiles",
                "FROM media_assets",
            )
        ):
            captured.append((statement, params))

    for phase, changed in (("cold", 200), ("warm", 0), ("one", 1), ("all", 200)):
        if phase != "cold":
            async with engine.begin() as conn:
                await _change(conn, changed)
        known = {
            mid: (item.chat_id, item.last_event_seq, item.last_read_seq)
            for mid, item in previous.items()
        }
        async with cluster.database("chat")() as session:
            service = Services(session, cluster.config("chat")).conversations
            async with service.uow.transaction(snapshot=True):
                # Both methods must reuse this exact repeatable read transaction.
                service.uow = Mock(transaction=Mock(return_value=nullcontext()))
                conn = await session.connection()
                captured = []
                event.listen(conn.sync_connection, "before_cursor_execute", capture)
                before = await service.snapshot(READER, known)
                original = captured
                captured = []
                after = await service.snapshot_v2(READER, known, set(previous))
                event.remove(conn.sync_connection, "before_cursor_execute", capture)
                if phase == "warm":
                    await _compare_v1_queries(service, known, record_property)
                assert await _measure(conn, original, "v1_" + phase, record_property) == {
                    "entries": 200,
                    "previews": 200,
                    "counters": changed,
                }
                assert await _measure(conn, captured, "v2_" + phase, record_property) == {
                    "entries": 200,
                    "previews": changed,
                    "counters": changed,
                }

        assert before.total == after.total == 200 and before.own_avatar_id == after.own_avatar_id
        assert len(before.reuse) == 200 - changed
        reuse = set(before.reuse)
        expected = [
            replace(item, unread_count=previous[item.membership_id].unread_count)
            if item.membership_id in reuse
            else item
            for item in before.items
        ]
        decoded = WIRE.validate_json(WIRE.dump_json(after))
        # Compare the real Chat contracts on one SQL snapshot. The end-to-end
        # Inbox tests exercise the Go preview cache across successive requests.
        items = []
        for row in decoded.items:
            mid = row.entry.membership_id
            assert (row.unread_count is None) == (row.last_message == "reuse") == (mid in reuse)
            items.append(
                chat_item(
                    row.entry,
                    row.peer,
                    row.avatar_id,
                    previous[mid].last_message if mid in reuse else row.last_message,
                    previous[mid].unread_count if mid in reuse else row.unread_count,
                )
            )
        previous = {item.membership_id: item for item in items}
        assert sorted(items, key=lambda x: x.sort_key) == sorted(expected, key=lambda x: x.sort_key)
        assert all(
            item.unread_count == item.last_event_seq - 1
            and item.last_message.text == f"item {item.last_event_seq}"
            for item in items
        )
        if phase == "warm":
            assert all(item.peer.display_name == "Updated" and item.read_receipts for item in items)

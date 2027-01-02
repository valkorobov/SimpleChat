"""Rate-limited initial history for disposable load projects only."""

import asyncio
from contextlib import asynccontextmanager
from time import monotonic

GROUP_MESSAGES = 100_000
FIRST_POPULATED_DIRECT = 51
WAL = "SELECT (pg_current_wal_insert_lsn() - '0/0'::pg_lsn)::bigint"

# The rows inserted by this statement are the entire source of its events.
# A cancelled transaction can never leave a message without its event.
INSERT = """
WITH batch AS (
    INSERT INTO messages(id, chat_id, sender_id, client_message_id, submission_digest,
                         kind, text, created_seq, updated_seq, content_version, created_at)
    SELECT gen_random_uuid(), id, $1::uuid, gen_random_uuid(),
           sha256(convert_to('fixture ' || seq, 'UTF8')), 'text', 'Synthetic history ' || seq,
           seq, seq, 1, $2::timestamptz - (last_event_seq - seq) * interval '1 second'
    FROM chats CROSS JOIN generate_series($3::bigint, $4::bigint) seq
    WHERE id = ANY($5::uuid[])
    RETURNING chat_id, created_seq, id, created_at
)
INSERT INTO chat_events(chat_id, seq, kind, entity_id, created_at)
SELECT chat_id, created_seq, 'message.created', id, created_at FROM batch
"""


def initialize(setup):
    if setup.batch_size < 1 or setup.rows_per_second <= 0:
        raise ValueError("Invalid history batch size or rate")
    setup.data["seed"] = {
        "batch_size": setup.batch_size,
        "rows_per_second": setup.rows_per_second,
        "committed_batches": 0,
        "committed_messages": 0,
        "throttle_s": 0.0,
        "reduced_batches": 0,
        "phases": {},
    }


@asynccontextmanager
async def phase(setup, connection, name):
    if setup is None:
        yield
        return
    setup.stage(name)
    info = setup.data["seed"]["phases"][name] = {"wal_bytes": None}
    started = monotonic()
    try:
        # WAL is cluster-wide. Don't query a connection during cancellation.
        before = await connection.fetchval(WAL)
        if name != "seed_history":
            await setup.before_batch()
        yield
        info["wal_bytes"] = await connection.fetchval(WAL) - before
    finally:
        info["seconds"] = round(monotonic() - started, 4)


def batches(chats, accounts, size):
    for first in range(1, GROUP_MESSAGES + 1, size):
        yield accounts[0], first, min(first + size - 1, GROUP_MESSAGES), chats[:1]
    for first in range(FIRST_POPULATED_DIRECT, len(chats), size):
        yield accounts[200], 1, 1, chats[first : first + size]


async def write(setup, db, chats, accounts, anchor):
    progress = setup.data["seed"]
    for sender, first, last, rooms in batches(chats, accounts, setup.batch_size):
        count = (last - first + 1) * len(rooms)
        factor = await setup.before_batch()
        if not 0 < factor <= 1:
            raise ValueError("Invalid history rate multiplier")
        started = monotonic()
        async with db.transaction():
            status = await db.execute(INSERT, sender, anchor, first, last, rooms)
            if status != f"INSERT 0 {count}":
                raise RuntimeError("Incomplete history batch")
        progress["committed_batches"] += 1
        progress["committed_messages"] += count
        progress["reduced_batches"] += int(factor < 1)
        # Each batch has its own clock. A slow commit or a pressure pause
        # cannot earn credit towards the next batch.
        committed = monotonic()
        delay = count / (setup.rows_per_second * factor) - (committed - started)
        if delay > 0:
            await asyncio.sleep(delay)
            progress["throttle_s"] += monotonic() - committed


async def verify(identity, db, chats):
    counts = dict(
        await identity.fetchrow("""
        SELECT (SELECT count(*) FROM accounts) AS accounts,
               (SELECT count(*) FROM profiles) AS profiles,
               (SELECT count(*) FROM sessions) AS sessions,
               (SELECT bool_and(revoked_at IS NULL AND access_expires_at > now())
                FROM sessions) AS valid
    """)
    )
    if not counts.pop("valid") or counts != {"accounts": 1000, "profiles": 1000, "sessions": 300}:
        raise RuntimeError("Unexpected Identity fixture")
    # Each table has a unique key on (chat_id, seq). A full join plus
    # min, max and count proves continuity and also catches orphan events.
    # The index order lets PostgreSQL merge the two streams without having
    # to build a hash table for the entire history during a load check.
    rows = await db.fetch("""
        WITH history AS (
            SELECT chat_id, min(seq) AS first, max(seq) AS last, count(*) AS n,
                   bool_and(m.id IS NOT NULL AND e.entity_id IS NOT NULL
                            AND e.entity_id=m.id AND e.kind='message.created'
                            AND e.created_at=m.created_at AND m.updated_seq=seq) AS valid
            FROM (SELECT id, chat_id, created_seq AS seq, updated_seq, created_at
                  FROM messages ORDER BY chat_id, created_seq) m
            FULL JOIN (SELECT chat_id, seq, kind, entity_id, created_at
                       FROM chat_events ORDER BY chat_id, seq) e USING (chat_id, seq)
            GROUP BY chat_id
        ), members AS (
            SELECT chat_id, count(*) AS participants FROM memberships GROUP BY chat_id
        )
        SELECT c.id, c.kind, d.chat_id IS NOT NULL AS direct, c.last_event_seq, members.participants,
               h.first, h.last, coalesce(h.n,0) AS messages, h.valid
        FROM chats c LEFT JOIN direct_chats d ON d.chat_id=c.id
        LEFT JOIN history h ON h.chat_id=c.id LEFT JOIN members ON members.chat_id=c.id
    """)
    by_id = {row["id"]: row for row in rows}
    if len(chats) != 250 or by_id.keys() != set(chats):
        raise RuntimeError("Unexpected chat population")
    for index, chat in enumerate(chats):
        row = by_id[chat]
        expected = GROUP_MESSAGES if index == 0 else int(index >= FIRST_POPULATED_DIRECT)
        if (
            row["kind"] != ("group" if index == 0 else "direct")
            or row["direct"] != (index != 0)
            or row["participants"] != (200 if index == 0 else 2)
            or row["last_event_seq"] != expected
            or row["messages"] != expected
            or (expected and not row["valid"])
            or (expected and (row["first"], row["last"]) != (1, expected))
        ):
            raise RuntimeError("Inconsistent memberships, cursor or history")
    messages = sum(row["messages"] for row in rows)
    return counts | {
        "chats": len(rows),
        "memberships": sum(row["participants"] for row in rows),
        "messages": messages,
        "events": messages,
        "empty_direct": sum(row["direct"] and not row["messages"] for row in rows),
        "populated_direct": sum(row["direct"] and row["messages"] == 1 for row in rows),
    }

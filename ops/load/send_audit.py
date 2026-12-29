"""Reconcile synthetic HTTP sends by sender and client key in the disposable database."""

import asyncio
from collections import Counter
from dataclasses import dataclass
from uuid import UUID


@dataclass(slots=True)
class Send:
    user: int
    chat: int
    body: dict
    deadline: float
    start: float
    retry: bool
    status: int | str = "interrupted"
    end: float | None = None
    ack: str | None = None

    @property
    def key(self):
        return self.body["client_message_id"]


# The fixture gives each sender a stable membership. Look up the sender from it,
# then match the idempotency key even if a buggy server wrote to the wrong chat.
# Check every message.created event for that ID, including unexpected extra seqs.
RECONCILE = """
    SELECT m.client_message_id, m.id, m.chat_id, m.text,
           (e.chat_id = m.chat_id AND e.seq = m.created_seq) AS valid_event,
           (SELECT count(*) FROM memberships r WHERE r.chat_id=m.chat_id
                AND r.account_id<>m.sender_id AND NOT r.muted) AS recipients
    FROM unnest($1::uuid[], $2::uuid[]) AS expected(member_id, client_id)
    JOIN memberships a ON a.id=expected.member_id
    JOIN messages m ON m.sender_id=a.account_id AND m.client_message_id=expected.client_id
    LEFT JOIN chat_events e ON e.entity_id=m.id AND e.kind='message.created'
"""


async def reconcile(load, db):
    sends = load.sends
    if len({s.key for s in sends}) != len(sends):
        raise RuntimeError("The generator reused a primary send key")
    rows = await db.fetch(
        RECONCILE,
        [load.members[s.chat, s.user] for s in sends],
        [UUID(s.key) for s in sends],
    )
    counts = Counter(pushes=0)
    found = {}
    for row in rows:
        key = str(row["client_message_id"])
        if key in found:
            counts["duplicate_event_or_message"] += 1
        else:
            found[key] = row
            counts["pushes"] += row["recipients"]
        if not row["valid_event"]:
            counts["invalid_event"] += 1
    counts["written"] = len(found)
    outcomes = Counter()
    for send in sends:
        row = found.get(send.key)
        if row:
            if str(row["chat_id"]) != load.chats[send.chat] or row["text"] != send.body["text"]:
                counts["wrong_content_or_chat"] += 1
            if send.ack and str(row["id"]) != send.ack:
                counts["wrong_ack"] += 1
            state = "confirmed" if send.ack else "written_unconfirmed"
        else:
            state = "confirmed_missing" if send.ack else "missing"
        counts[state] += 1
        outcomes[f"{send.status} {state}"] += 1
    for name in (
        "duplicate_event_or_message",
        "invalid_event",
        "wrong_content_or_chat",
        "wrong_ack",
        "confirmed_missing",
    ):
        if counts[name]:
            load.errors[name] += counts[name]
    return dict(counts) | {"by_status": dict(outcomes)}, found


async def wait_for_writers(db):
    # A client timeout can precede COMMIT. Allow a full internal RPC budget and
    # then wait for in-flight transactions that may still write messages.
    await asyncio.sleep(4)
    active = """
        SELECT EXISTS (
            SELECT FROM pg_locks WHERE relation='messages'::regclass
            AND database=(SELECT oid FROM pg_database WHERE datname=current_database())
            AND pid<>pg_backend_pid() AND mode='RowExclusiveLock'
        )
    """
    async with asyncio.timeout(30):
        while await db.fetchval(active):  # noqa: ASYNC110 - PostgreSQL owns these locks
            await asyncio.sleep(0.25)


async def replay(load, db, found):
    """Run separately after the initial reconciliation. Never change first-attempt counters."""
    counts = Counter()
    acknowledged = {}
    for send in load.sends:
        if send.ack:
            continue
        row = found.get(send.key)
        expected = 200 if row else 201
        result = await load.api(
            send.user,
            f"/chats/{load.chats[send.chat]}/messages",
            method="POST",
            payload=send.body,
            membership=load.members[send.chat, send.user],
            expected=expected,
            operation="recovery",
        )
        if (
            not result
            or result["client_message_id"] != send.key
            or (row and result["message_id"] != str(row["id"]))
        ):
            load.errors["recovery"] += 1
            continue
        counts["existing" if row else "created"] += 1
        acknowledged[send.key] = result["message_id"]
    after, stored = await reconcile(load, db)
    if after["written"] != len(load.sends):
        load.errors["incomplete_recovery"] += 1
    for key, message_id in acknowledged.items():
        if key not in stored or str(stored[key]["id"]) != message_id:
            load.errors["wrong_recovered_ack"] += 1
    return dict(counts) | {"database": after}

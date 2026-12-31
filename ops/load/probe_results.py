"""Join disposable HTTP traces in memory and discard their correlation IDs."""

import asyncio
import json
from collections import Counter
from contextlib import asynccontextmanager
from math import ceil
from uuid import uuid4

# Go Inbox exports its own ring in place of the Python probe.
PROBED_ROLES = ("inbox", "chat", "identity", "profile")


async def explain_writes(db):
    """Measure the real AFTER INSERT trigger before load, then roll back all probe rows."""
    result = {}
    tx = db.transaction()
    await tx.start()
    try:
        # SET ROLE alone does not apply the role's login-time settings. The chat
        # trigger is gated on simplechat.service and is skipped during seeding.
        await db.execute("SET LOCAL ROLE sc_chat_write")
        await db.execute("SET LOCAL simplechat.service = 'chat'")
        for kind, user, seq in (("direct", "load0200", 0), ("group", "load0000", 100000)):
            row = await db.fetchrow(
                """
                SELECT c.id, m.account_id FROM memberships m
                JOIN chat_profiles p ON p.account_id=m.account_id
                JOIN chats c ON c.id=m.chat_id
                WHERE current_database()='chat_db' AND p.username=$1
                  AND c.kind=$2 AND c.last_event_seq=$3
            """,
                user,
                kind,
                seq,
            )
            if not row:
                raise RuntimeError("Expected the freshly seeded Chat fixture")
            samples = result[kind] = []
            # One warmup and five samples. Keep only scalar counters. PostgreSQL's
            # root plan buffers and WAL do not include the separate AFTER trigger.
            for i in range(6):
                message_id = uuid4()
                raw = await db.fetchval(
                    """
                    EXPLAIN (ANALYZE, BUFFERS, WAL, FORMAT JSON)
                    INSERT INTO messages(id,chat_id,sender_id,client_message_id,submission_digest,
                                         kind,text,created_seq,updated_seq,content_version,created_at)
                    VALUES ($1,$2,$3,gen_random_uuid(),sha256('probe'::bytea),
                            'text','Probe',$4,$4,1,now())
                    ON CONFLICT (sender_id,client_message_id) DO NOTHING RETURNING id
                """,
                    message_id,
                    row["id"],
                    row["account_id"],
                    seq + i + 1,
                )
                plan = json.loads(raw)[0]
                trigger = next(
                    (t for t in plan["Triggers"] if t["Trigger Name"] == "schedule_new_message"),
                    None,
                )
                if not trigger or trigger["Calls"] != 1:
                    raise RuntimeError("Expected exactly one message notification trigger")
                if not i:
                    continue
                # Only the publisher can read the queued commands. Run each
                # INSERT and its trigger with the actual writer's grants.
                await db.execute("SET LOCAL ROLE sc_chat")
                recipients = await db.fetchval(
                    """
                    SELECT count(*) FROM service_outbox
                    WHERE kind='push.message' AND payload->>'message_id'=$1
                """,
                    str(message_id),
                )
                await db.execute("SET LOCAL ROLE sc_chat_write")
                samples.append(
                    {
                        "execution_ms": plan["Execution Time"],
                        "trigger_ms": trigger["Time"],
                        "recipients": recipients,
                        "plan_shared_hits": plan["Plan"]["Shared Hit Blocks"],
                        "plan_shared_reads": plan["Plan"]["Shared Read Blocks"],
                        "plan_wal_bytes": int(plan["Plan"]["WAL Bytes"]),
                    }
                )
    finally:
        await tx.rollback()
    return result


async def postgres_counters(db):
    # The observer uses profile_db. These two database totals exclude our
    # polling transactions. WAL is cluster-wide and includes all seven DBs.
    # Use the insertion point for a live reading, as pg_stat_wal can lag.
    return await db.fetchrow("""
        SELECT i.xact_commit + i.xact_rollback AS identity_transactions,
               c.xact_commit + c.xact_rollback AS chat_transactions,
               pg_wal_lsn_diff(pg_current_wal_insert_lsn(), '0/0')::bigint
                   AS cluster_wal_lsn_bytes
        FROM pg_stat_database i CROSS JOIN pg_stat_database c
        WHERE i.datname = 'identity_db' AND c.datname = 'chat_db'
    """)


@asynccontextmanager
async def probe_database(stack, result):
    """Sample backend states across the isolated cluster using an idle fixture connection."""
    db = stack.databases["profile"]
    stop = asyncio.Event()
    observations = result["postgres"] = {"samples": 0}
    detailed = getattr(stack, "session_diagnostics", False)
    if detailed:
        before = await postgres_counters(db)

    async def poll():
        while not stop.is_set():
            rows = await db.fetch("""
                SELECT datname, usename, state, wait_event_type, wait_event,
                       CASE WHEN wait_event_type = 'Lock'
                            THEN cardinality(pg_blocking_pids(pid)) > 0 ELSE false END AS blocked,
                       extract(epoch FROM clock_timestamp() - xact_start)::float AS age
                FROM pg_stat_activity
                WHERE datname IN ('chat_db', 'identity_db')
                  AND usename IN ('sc_chat', 'sc_chat_read', 'sc_chat_write', 'sc_identity', 'sc_session')
                  AND state <> 'idle'
            """)
            observations["samples"] += 1
            for row in rows:
                wait = row["wait_event_type"] or "running"
                if row["wait_event"]:
                    wait += "." + row["wait_event"]
                # Preserve the totals per database while separating the two logins.
                for key in (row["datname"], row["usename"]):
                    counters = observations.setdefault(key, Counter())
                    counters[row["state"] + " " + wait] += 1
                    counters["blocked"] += int(row["blocked"])
                    counters["oldest_transaction_s"] = max(
                        counters["oldest_transaction_s"], row["age"] or 0
                    )
            try:
                await asyncio.wait_for(stop.wait(), 0.2)
            except TimeoutError:
                pass

    task = asyncio.create_task(poll())
    try:
        yield
    finally:
        stop.set()
        await task
        if detailed:
            after = await postgres_counters(db)
            if not before or not after or any(after[k] < before[k] for k in before.keys()):
                raise RuntimeError("Missing or reset PostgreSQL counters")
            result["postgres_delta"] = {k: after[k] - before[k] for k in before.keys()}


async def diagnostics(stack):
    async def read(role):
        if role == "inbox" and getattr(stack, "inbox_impl", "python") == "go":
            return await go_requests(stack, role)
        raw = await stack.compose("exec", "-T", role, "cat", "/tmp/inbox-metrics.json")
        return role, json.loads(raw)

    return dict(await asyncio.gather(*(read(role) for role in PROBED_ROLES)))


async def go_requests(stack, role):
    raw = await stack.compose(
        "exec",
        "-T",
        role,
        "wget",
        "-qO-",
        "-T",
        "10",
        "http://127.0.0.1:8000/internal/diagnostics",
    )
    return role, {"_requests": json.loads(raw)}


async def go_timings(stack):
    roles = ["chat-write"]
    if "chat-read" in stack.pool_limits:
        roles.append("chat-read")
    if getattr(stack, "session_mode", None) == "go":
        roles.append("session")
    return dict(await asyncio.gather(*(go_requests(stack, role) for role in roles)))


def correlate(traffic, samples):
    # Each service has a bounded ring. Keep unmatched client observations
    # visible, rather than silently dropping a failed or evicted request.
    rows = []
    for trace, (operation, status) in traffic.traces.items():
        if operation not in {"send", "retry", "list", "history", "search", "denied"}:
            continue
        client = traffic.timings.get(trace, {})
        records = {"client": client}
        for role in (*PROBED_ROLES, "chat-read", "chat-write", "session"):
            record = samples.get(role, {}).get("_requests", {}).get(trace)
            if record:
                records[role] = record
        for metrics in records.values():
            if not all(type(v) is int and v >= 0 for v in metrics.values()):
                raise ValueError("Invalid request timing")
        rows.append({"operation": operation, "status": status, **records})
    return sorted(rows, key=lambda row: row["client"].get("offset", 0))


def difference(before, after, traces=None):
    result = {}
    for role, values in after.items():
        metrics = result[role] = {}
        previous = before[role]
        for key, row in values.items():
            if key.startswith("_"):
                continue
            count, total, peak = row
            n, s, _ = previous.get(key, [0, 0, 0])
            if count > n:
                metrics[key] = {
                    "n": count - n,
                    "sum": round(total - s, 7),
                    "max_since_start": peak,
                }
            elif count < n:
                raise RuntimeError("Server counters were reset")
        lag = sorted(values.get("_lag", [])[len(previous.get("_lag", [])) :])
        if lag:
            metrics["loop_lag"].update(
                p95=lag[ceil(0.95 * len(lag)) - 1],
                p99=lag[ceil(0.99 * len(lag)) - 1],
                max=lag[-1],
            )
        samples = Counter(values.get("_cpu", {})) - Counter(previous.get("_cpu", {}))
        if samples:
            stages = Counter()
            for stack, count in samples.items():
                stages[stack.partition(" ")[0]] += count
            metrics["cpu_samples"] = {
                "n": sum(samples.values()),
                "by_stage": dict(stages),
                "top": dict(samples.most_common(30)),
            }

    if traces:
        # Go records per-request counters, Python exports cumulative totals.
        # Only account for this window's traces, excluding warmup and prior windows.
        inbox = after.get("inbox", {})
        if inbox.keys() == {"_requests"}:
            requests = inbox["_requests"]
            rows = [requests[key] for key in traces if key in requests]
            for key in ("rows", "count_hits", "preview_hits", "invalid_snapshot", "list_retry"):
                samples = [row[key] for row in rows if key in row]
                if samples:
                    result["inbox"][key] = {"n": len(samples), "sum": sum(samples)}
        outcomes = Counter()
        for trace, (operation, status) in traces.items():
            # Missing upstream evidence is distinct from a known timeout.
            chain = [f"{operation} {status}"]
            for role in PROBED_ROLES:
                hop = after.get(role, {}).get("_traces", {}).get(trace)
                if hop:
                    chain.append(f"{role} {hop}")
            if len(chain) == 1:
                chain.append("unknown")
            outcomes[" / ".join(chain)] += 1
        result["paths"] = dict(outcomes)
    return result

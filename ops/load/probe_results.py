"""Join disposable HTTP traces in memory, retaining only aggregate outcomes."""

import asyncio
import json
from collections import Counter
from contextlib import asynccontextmanager
from math import ceil
from uuid import uuid4

# Only these services run the Python probe from inbox-diagnostics.yaml.
PROBED_ROLES = ("inbox", "chat", "identity")


async def explain_writes(db):
    """Measure the real AFTER INSERT trigger before load, then roll back all probe rows."""
    result = {}
    tx = db.transaction()
    await tx.start()
    try:
        # SET ROLE alone does not apply the role's login-time settings. The chat
        # trigger is gated on simplechat.service and is skipped during seeding.
        await db.execute("SET LOCAL ROLE sc_chat")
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
                recipients = await db.fetchval(
                    """
                    SELECT count(*) FROM service_outbox
                    WHERE kind='push.message' AND payload->>'message_id'=$1
                """,
                    str(message_id),
                )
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


@asynccontextmanager
async def probe_database(stack, result):
    """Sample backend states across the isolated cluster using an idle fixture connection."""
    db = stack.databases["profile"]
    stop = asyncio.Event()
    observations = result["postgres"] = {"samples": 0}

    async def poll():
        while not stop.is_set():
            rows = await db.fetch("""
                SELECT datname, usename, state, wait_event_type, wait_event,
                       CASE WHEN wait_event_type = 'Lock'
                            THEN cardinality(pg_blocking_pids(pid)) > 0 ELSE false END AS blocked,
                       extract(epoch FROM clock_timestamp() - xact_start)::float AS age
                FROM pg_stat_activity
                WHERE datname IN ('chat_db', 'identity_db')
                  AND usename IN ('sc_chat', 'sc_chat_read', 'sc_chat_write', 'sc_identity')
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


async def diagnostics(stack):
    async def read(role):
        raw = await stack.compose("exec", "-T", role, "cat", "/tmp/inbox-metrics.json")
        return role, json.loads(raw)

    return dict(await asyncio.gather(*(read(role) for role in PROBED_ROLES)))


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
        admissions = values.get("_admission", [])[len(previous.get("_admission", [])) :]
        if admissions:
            waits = sorted(seconds for seconds, _, _ in admissions)
            metrics["admission"] = {
                "admitted": sum(active > 0 for _, active, _ in admissions),
                "rejected": sum(active == 0 for _, active, _ in admissions),
                "queued": sum(active > 0 and waiting > 0 for _, active, waiting in admissions),
                "peak_active": max(active for _, active, _ in admissions),
                "peak_waiting": max(waiting for _, _, waiting in admissions),
                "p95_s": waits[ceil(0.95 * len(waits)) - 1],
                "max_s": waits[-1],
            }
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

"""Measure the synthetic Notifications consumer separately from Chat reconciliation."""

import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from time import monotonic

import asyncpg
import topology


@asynccontextmanager
async def warmup_activity(stack, report):
    """Watch only the cold read, before any measured traffic. Never fetch SQL."""
    data = {"polls": 0, "reader": Counter(), "maintenance": Counter()}
    report.setdefault("warmup_activity", []).append(data)
    done = asyncio.Event()

    async def observe():
        while not done.is_set():
            rows = await stack.databases["chat"].fetch("""
                SELECT usename = 'sc_chat_read' AS reader,
                       coalesce(wait_event_type || '.' || wait_event, 'running') AS wait
                FROM pg_stat_activity WHERE datname=current_database() AND state='active'
                  AND (usename='sc_chat_read' OR backend_type='autovacuum worker')
            """)
            data["polls"] += 1
            for row in rows:
                data["reader" if row["reader"] else "maintenance"][row["wait"]] += 1
            try:
                await asyncio.wait_for(done.wait(), 0.2)
            except TimeoutError:
                pass

    async with asyncio.TaskGroup() as jobs:
        jobs.create_task(observe())
        try:
            yield
        finally:
            done.set()


class NotificationTail:
    def __init__(self, conn, result):
        self.conn = conn
        self.result = result
        self.task = None
        self.samples = []
        self.before = result["settle"]["notifications"]
        # The synthetic fixture has 200 members in the group. The first
        # send of each 20 goes to that group, except in private-only mode.
        n = result["scheduled"]
        groups = 0 if result["case"] == "private" else (n + 19) // 20
        self.expected = self.before + n + 198 * groups

    def start(self):
        self.origin = monotonic()
        self.task = asyncio.create_task(self.observe())

    async def observe(self):
        while True:
            start = monotonic()
            count = await self.conn.fetchval(
                "SELECT count(*) FROM service_inbox WHERE consumer='notifications.v1'"
            )
            end = monotonic()
            self.samples.append((start - self.origin, end - self.origin, count))
            if count >= self.expected:
                return
            await asyncio.sleep(max(0, start + 0.2 - end))

    async def finish(self, target):
        if target != self.expected:
            raise RuntimeError("Unexpected fan-out for topology fixture")
        async with asyncio.timeout(10):
            await self.task
        if self.samples[-1][2] != target:
            raise RuntimeError("Unexpected Notifications count")
        first = self.samples[0]
        # Bound the completion time by the start of the previous poll and
        # the end of the first full poll. A full initial poll is left censored.
        low = self.samples[-2][0] if len(self.samples) > 1 else 0
        high = self.samples[-1][1]
        self.result["notification_tail"] = {
            "pending_first": target - first[2],
            "first_ms": round(first[1] * 1000, 3),
            "complete_first": len(self.samples) == 1,
            "lower_ms": round(low * 1000, 3),
            "upper_ms": round(high * 1000, 3),
            "polls": len(self.samples),
        }

    def adjust_clock(self, clock):
        """Bound the marker transit time using the two SSH clock probes."""
        row = self.result["notification_tail"]
        gap = self.origin * 1000 - clock["estimated_end_us"] / 1000
        uncertainty = clock["uncertainty_us"] / 1000
        lo = max(0, gap - uncertainty)
        hi = max(0, gap + uncertainty)
        row["marker_ms"] = [round(lo, 3), round(hi, 3)]
        if not row["complete_first"]:
            row["lower_ms"] = round(row["lower_ms"] + lo, 3)
        for key in ("first_ms", "upper_ms"):
            row[key] = round(row[key] + hi, 3)


@asynccontextmanager
async def notification_tail(stack, result):
    if not stack.storage_topology:
        yield None
        return
    service = topology.destination(stack.storage_topology, "notifications")
    conn = await asyncpg.connect(
        host="127.0.0.1",
        port=await stack.port(service, 5432),
        database="notifications_db",
        user="simplechat",
        password=stack.env["LOAD_DB_PASSWORD"],
        command_timeout=10,
        server_settings={
            "default_transaction_read_only": "on",
            "application_name": "tail-observer",
        },
    )
    tail = NotificationTail(conn, result)
    try:
        yield tail
    finally:
        if tail.task:
            tail.task.cancel()
            await asyncio.gather(tail.task, return_exceptions=True)
        await conn.close(timeout=5)


async def checkpoints(stack):
    result = {}
    for service, owners in stack.pg_owners.items():
        result[service] = tuple(
            await stack.databases[owners[0]].fetchrow(
                "SELECT num_done, stats_reset FROM pg_stat_checkpointer"
            )
        )
    return result


async def wait_checkpoints(stack, before):
    start = monotonic()
    while True:
        now = await checkpoints(stack)
        if any(now[k][1] != before[k][1] or now[k][0] < before[k][0] for k in before):
            raise RuntimeError("Checkpoint counters reset")
        delta = {k: now[k][0] - before[k][0] for k in before}
        seconds = monotonic() - start
        if all(delta.values()) or seconds >= 720:
            return {"seconds": round(seconds, 2), "done": delta, "complete": all(delta.values())}
        await asyncio.sleep(min(5, 720 - seconds))

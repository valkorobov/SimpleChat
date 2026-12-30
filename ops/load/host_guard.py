"""Read-only safety checks for a disposable project sharing a host with SimpleChat."""

import asyncio
from contextlib import asynccontextmanager

from idle import host as host_status
from idle import host_memory
from read_metrics import inspect, swap_pages


async def state(stack):
    ids = await inspect(stack, "ps", "-q", "--filter", "name=^/simplechat-")
    if not ids:
        raise RuntimeError("No running SimpleChat reference installation")
    template = '{{.Id}} {{.RestartCount}} {{.State.Running}} {{with index .State "Health"}}{{.Status}}{{else}}none{{end}}'
    rows = (await inspect(stack, "inspect", "--format", template, *ids.split())).splitlines()
    if any(row.split()[2:] not in (["true", "healthy"], ["true", "none"]) for row in rows):
        raise RuntimeError("Reference application unhealthy")
    return sorted(rows)


async def check(stack, baseline, result):
    if baseline is None:
        return
    now = await state(stack)
    result["reference"] = {
        "running": len(now),
        "healthy": sum(row.endswith(" healthy") for row in now),
        "unchanged": baseline == now,
    }
    host = result["host"]
    if now != baseline:
        raise RuntimeError("Reference application changed")
    # Test the current firmware flag as well as the reference app. Historical
    # throttling (bit 18) may predate the run by days and is not a stop signal.
    flags = (await asyncio.to_thread(host_status)).get("pi_throttled_flags")
    host["pi_throttled_flags"] = flags
    if flags is not None and flags & 4:
        raise RuntimeError("Host currently throttled")
    if (host["temperature_max_mC"] or 0) >= 75000:
        raise RuntimeError("Thermal safety threshold reached")
    if (host.get("pswpout_pages") or 0) > 256 or (host.get("pswpin_pages") or 0) > 256:
        raise RuntimeError("Swap safety threshold reached")
    if (
        host["mem_available_min_bytes"] is not None
        and host["mem_available_min_bytes"] < 512 * 1024**2
    ):
        raise RuntimeError("Insufficient free memory")


@asynccontextmanager
async def protect(stack, baseline, *, resources=None):
    """Abort prolonged windows on the same conditions as the post-run guard."""
    if baseline is None:
        yield
        return
    done = asyncio.Event()
    before = swap_pages()

    async def verify():
        if resources:
            await resources()
        host = host_memory()
        pages = swap_pages()
        await check(
            stack,
            baseline,
            {
                "host": {
                    "temperature_max_mC": host.get("temperature_mC"),
                    "mem_available_min_bytes": host.get("MemAvailable"),
                    **{
                        name + "_pages": pages[name] - before[name]
                        for name in before.keys() & pages.keys()
                    },
                }
            },
        )

    async def periodic():
        while not done.is_set():
            try:
                await asyncio.wait_for(done.wait(), 20)
            except TimeoutError:
                await verify()

    await verify()
    async with asyncio.TaskGroup() as jobs:
        jobs.create_task(periodic())
        try:
            yield
        finally:
            done.set()
    if resources:
        # Also check the last partial interval following project teardown.
        await verify()


@asynccontextmanager
async def connections(stack, result):
    # A separate, otherwise idle connection avoids concurrent operations with
    # the outbox sampler. The seed/observer login is excluded from all counts.
    conn = stack.databases["realtime"]
    peaks = result["postgres_peak"] = {}

    async def sample():
        rows = await conn.fetch("""
            SELECT usename, count(*) AS n FROM pg_stat_activity
            WHERE usename IN ('sc_chat','sc_chat_read','sc_chat_write','sc_inbox','sc_identity','sc_session')
            GROUP BY usename
        """)
        current = {row["usename"][3:].replace("_", "-"): row["n"] for row in rows}
        current["chat_total"] = sum(current.get(k, 0) for k in ("chat", "chat-read", "chat-write"))
        current["identity_total"] = current.get("identity", 0) + current.get("session", 0)
        for key, value in current.items():
            peaks[key] = max(peaks.get(key, 0), value)

    done = asyncio.Event()

    async def observe():
        while not done.is_set():
            await sample()
            try:
                await asyncio.wait_for(done.wait(), 1)
            except TimeoutError:
                pass

    async with asyncio.TaskGroup() as jobs:
        jobs.create_task(observe())
        try:
            yield
        finally:
            done.set()

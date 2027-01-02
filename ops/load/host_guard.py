"""Read-only safety checks for a disposable project sharing a host with SimpleChat."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager

import asyncpg
from idle import host as host_status
from idle import host_memory
from read_metrics import inspect, swap_pages


def safety_stop(stack, reason, message, **observed):
    # Only the first reason and the numeric observations survive. A later
    # recovery or cleanup failure must not mask the original stop condition.
    if getattr(stack, "realtime_probe", False):
        stack.storage_meta.setdefault("safety_stop", {"reason": reason, **observed})
    return RuntimeError(message)


async def state(stack):
    ids = await inspect(stack, "ps", "-q", "--filter", "name=^/simplechat-")
    if not ids:
        raise safety_stop(
            stack, "reference_missing", "No running SimpleChat reference installation"
        )
    template = '{{.Id}} {{.RestartCount}} {{.State.Running}} {{with index .State "Health"}}{{.Status}}{{else}}none{{end}}'
    # On a Pi, one delayed probe can precede a prolonged I/O stall. The
    # Realtime pilot stops on the first failure, before Docker exhausts retries.
    pilot = getattr(stack, "realtime_probe", False)
    if pilot:
        template += ' {{with index .State "Health"}}{{.FailingStreak}}{{else}}0{{end}} {{.Name}}'
    rows = (await inspect(stack, "inspect", "--format", template, *ids.split())).splitlines()
    if pilot:
        signatures = []
        for row in rows:
            signature, streak, name = row.rsplit(" ", 2)
            if int(streak) or signature.split()[2:] not in (["true", "healthy"], ["true", "none"]):
                # No Docker IDs, environment or probe output in the archive.
                stack.storage_meta.setdefault(
                    "reference_failure",
                    {"container": name.lstrip("/"), "failed_checks": int(streak)},
                )
                raise safety_stop(
                    stack, "reference_health", "Reference application failed a health check"
                )
            signatures.append(signature)
        rows = signatures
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
        raise safety_stop(stack, "reference_changed", "Reference application changed")
    # Test the current firmware flag as well as the reference app. Historical
    # throttling (bit 18) may predate the run by days and is not a stop signal.
    flags = (await asyncio.to_thread(host_status)).get("pi_throttled_flags")
    host["pi_throttled_flags"] = flags
    if flags is not None and flags & 4:
        raise safety_stop(stack, "throttled", "Host currently throttled", flags=flags)
    if (host["temperature_max_mC"] or 0) >= 75000:
        raise safety_stop(
            stack,
            "temperature",
            "Thermal safety threshold reached",
            temperature_max_mC=host["temperature_max_mC"],
        )
    if (host.get("pswpout_pages") or 0) > 256 or (host.get("pswpin_pages") or 0) > 256:
        raise safety_stop(
            stack,
            "swap",
            "Swap safety threshold reached",
            pswpout_pages=host.get("pswpout_pages"),
            pswpin_pages=host.get("pswpin_pages"),
        )
    if (
        host["mem_available_min_bytes"] is not None
        and host["mem_available_min_bytes"] < 512 * 1024**2
    ):
        raise safety_stop(
            stack,
            "memory",
            "Insufficient free memory",
            mem_available_min_bytes=host["mem_available_min_bytes"],
        )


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
async def observe_databases(stack):
    """Keep observers outside the timed interval, independent of seed/audit clients."""
    if not getattr(stack, "storage_topology", None):
        yield
        return
    async with AsyncExitStack() as cleanup:
        observers = {}
        for service in stack.pg_owners:
            conn = await asyncpg.connect(
                host="127.0.0.1",
                port=await stack.port(service, 5432),
                database="postgres",
                user="simplechat",
                password=stack.env["LOAD_DB_PASSWORD"],
                command_timeout=10,
                server_settings={
                    "application_name": "connection-observer",
                    "default_transaction_read_only": "on",
                },
            )
            cleanup.push_async_callback(conn.close, timeout=5)
            settings = await conn.fetchrow("""
                SELECT current_setting('max_connections')::int AS capacity,
                       current_setting('superuser_reserved_connections')::int +
                       current_setting('reserved_connections')::int AS reserved
            """)
            observers[service] = conn, dict(settings)
        stack.pg_observers = observers
        try:
            yield
        finally:
            del stack.pg_observers


async def topology_sample(stack, limits):
    """Sample each cluster once. Only application logins enter the service totals."""
    sql = """
        SELECT datname, usename, count(*) AS n FROM pg_stat_activity
        WHERE backend_type='client backend' GROUP BY datname, usename
    """
    samples = await asyncio.gather(*(conn.fetch(sql) for conn, _ in stack.pg_observers.values()))
    current = {}
    for service, rows in zip(stack.pg_observers, samples, strict=True):
        if not rows:
            raise RuntimeError("Missing connection sample")
        # Include the fixture itself in the capacity check, but not the workload.
        used = sum(row["n"] for row in rows)
        budget = limits[service]
        budget["client_peak"] = max(budget["client_peak"], used)
        if used >= budget["capacity"] - budget["reserved"]:
            raise RuntimeError("No free PostgreSQL client slots")
        owners = stack.pg_owners[service]
        logins = {owner: owner for owner in owners}
        if "chat" in owners:
            logins.update(chat_read="chat", chat_write="chat")
        if "identity" in owners:
            logins["session"] = "identity"
        counts = dict.fromkeys(logins, 0)
        for row in rows:
            user = row["usename"]
            if not user or not user.startswith("sc_"):
                continue
            role = user[3:]
            if role not in logins or row["datname"] != logins[role] + "_db":
                raise RuntimeError("Unexpected database or instance for application role")
            counts[role] += row["n"]
        current.update({k.replace("_", "-"): v for k, v in counts.items()})
        current[service] = sum(counts.values())
    current["app_total"] = sum(current[service] for service in stack.pg_owners)
    return current


@asynccontextmanager
async def connections(stack, result):
    peaks = result["postgres_peak"] = {}
    topology = getattr(stack, "storage_topology", None)
    if topology:
        limits = result["postgres_limits"] = {
            service: settings | {"client_peak": 0}
            for service, (_, settings) in stack.pg_observers.items()
        }

    async def sample():
        if topology:
            current = await topology_sample(stack, limits)
        else:
            rows = await stack.databases["realtime"].fetch("""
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

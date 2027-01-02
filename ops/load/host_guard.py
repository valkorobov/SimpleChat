"""Read-only safety checks for a disposable project sharing a host with SimpleChat."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from time import monotonic

import asyncpg
from idle import host as host_status
from idle import host_memory
from read_metrics import inspect, swap_pages

HEALTH_INTERVAL = 5
HEALTH_TIMEOUT = 4


def safety_stop(stack, reason, message, **observed):
    # Keep the first cause even if the host recovers during teardown.
    if hasattr(stack, "storage_meta"):
        setup = getattr(stack, "setup", None)
        if setup:
            observed["stage"] = setup.current
        stack.storage_meta.setdefault("safety_stop", {"reason": reason, **observed})
        if getattr(stack, "realtime_probe", False):
            from remote_load import abort_traffic

            abort_traffic()
    return RuntimeError(message)


async def state(stack):
    """Check current status AND completed probes since the previous snapshot."""
    if not hasattr(stack, "health_lock"):
        stack.health_lock = asyncio.Lock()
    started = monotonic()
    try:
        async with stack.health_lock, asyncio.timeout(HEALTH_TIMEOUT):
            signatures = await _reference(stack)
            if hasattr(stack, "storage_meta"):
                totals = stack.storage_meta.setdefault(
                    "health_monitor", {"checks": 0, "max_ms": 0, "elapsed_ms": 0}
                )
                elapsed = round((monotonic() - started) * 1000)
                totals["checks"] += 1
                totals["elapsed_ms"] += elapsed
                totals["max_ms"] = max(totals["max_ms"], elapsed)
            return signatures
    except TimeoutError as exc:
        raise safety_stop(stack, "docker_timeout", "Docker health check timed out") from exc
    except (OSError, ValueError, RuntimeError) as exc:
        if getattr(stack, "storage_meta", {}).get("safety_stop"):
            raise
        raise safety_stop(stack, "docker_observation", "Cannot monitor reference") from exc


async def _reference(stack):
    ids = await inspect(stack, "ps", "-q", "--filter", "name=^/simplechat-")
    if not ids:
        raise safety_stop(
            stack, "reference_missing", "No running SimpleChat reference installation"
        )
    # Do not request .Output, environment, commands or complete inspection data.
    template = (
        "{{.Id}} {{.RestartCount}} {{.State.Running}} "
        '{{with index .State "Health"}}{{.Status}} {{.FailingStreak}}{{else}}none 0{{end}} {{.Name}}'
        '{{with index .State "Health"}}{{range .Log}}|{{.End}}={{.ExitCode}}{{end}}{{end}}'
    )
    lines = (await inspect(stack, "inspect", "--format", template, *ids.split())).splitlines()
    if not lines or len(lines) != len(ids.split()):
        raise RuntimeError("Incomplete health history")
    # The first snapshot establishes the boundary. An old failure which had
    # already recovered before the pilot started is not attributed to this run.
    previous = getattr(stack, "probe_history", {})
    history, signatures = {}, []
    failure = None
    for line in lines:
        row, *logs = line.split("|")
        signature, streak, name = row.rsplit(" ", 2)
        cid, _, running, status = signature.split()
        records = [entry.rsplit("=", 1) for entry in logs]
        ends = [end for end, _ in records]
        history[cid] = ends[-1] if ends else None
        new = []
        if cid in previous:
            last = previous[cid]
            if last is not None and last not in ends:
                raise safety_stop(stack, "health_gap", "Lost reference health history")
            new = records[ends.index(last) + 1 :] if last is not None else records
        failures = max(int(streak), sum(int(code) != 0 for _, code in new))
        if failures or running != "true" or status not in ("healthy", "none"):
            if failure is None:
                failure = {"container": name.lstrip("/"), "failed_checks": failures}
        signatures.append(signature)
    # The final post-cleanup snapshot must be able to confirm recovery without
    # counting a failed probe twice. The original stop remains in the report.
    stack.probe_history = history
    if failure:
        getattr(stack, "storage_meta", {}).setdefault("reference_failure", failure)
        raise safety_stop(stack, "reference_health", "Reference application failed a health check")
    return sorted(signatures)


async def check(stack, baseline, result, *, firmware=True):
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
    flags = await check_firmware(stack) if firmware else None
    host["pi_throttled_flags"] = flags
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


async def check_firmware(stack):
    flags = (await asyncio.to_thread(host_status)).get("pi_throttled_flags")
    if flags is not None and flags & 4:
        raise safety_stop(stack, "throttled", "Host currently throttled", flags=flags)
    return flags


@asynccontextmanager
async def protect(stack, baseline, *, resources=None):
    """Abort prolonged windows on the same conditions as the post-run guard."""
    if baseline is None:
        yield
        return
    done = asyncio.Event()
    before = previous = swap_pages()
    if not {"pswpin", "pswpout"} <= before.keys():
        raise safety_stop(stack, "host_observation", "Missing initial swap counters")
    expect_temperature = bool(getattr(stack, "setup", None))

    async def verify(*, firmware=True):
        nonlocal previous, expect_temperature
        if resources:
            await resources()
        host = host_memory()
        pages = swap_pages()
        if (
            host.get("MemAvailable") is None
            or (expect_temperature and host.get("temperature_mC") is None)
            or any(pages.get(key, -1) < value for key, value in previous.items())
        ):
            raise safety_stop(stack, "host_observation", "Lost required host counters")
        previous = pages
        expect_temperature |= host.get("temperature_mC") is not None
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
            firmware=firmware,
        )

    async def periodic(period, sample):
        deadline = monotonic() + period
        while not done.is_set():
            try:
                await asyncio.wait_for(done.wait(), max(0, deadline - monotonic()))
            except TimeoutError:
                await sample()
                deadline = max(deadline + period, monotonic())

    await verify()
    async with asyncio.TaskGroup() as jobs:
        jobs.create_task(periodic(HEALTH_INTERVAL, lambda: verify(firmware=False)))
        # vcgencmd can stall independently of Docker or /proc.
        jobs.create_task(periodic(20, lambda: check_firmware(stack)))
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

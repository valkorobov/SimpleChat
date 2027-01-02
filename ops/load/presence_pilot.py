"""Measure Go Presence on the Raspberry Pi. Run the client entry point on the MacBook."""

import argparse
import asyncio
import json
import os
import subprocess
import sys
import traceback
from pathlib import Path
from time import monotonic

import host_guard
import httpx
import remote_load
import session_metrics
from compare_presence import metrics
from fixture import environment
from read_metrics import cpu_metrics, host_window, observers
from storage_probe import diskstats

SERIES = {"scout": 1, "main": 6, "control": 3, "fast": 3}
BASE_MESSAGES = 100199


async def visits(stack):
    # Compare both stores outside the CPU interval. No account IDs leave the host.
    index = "simplechat:{presence}:index"
    raw = await stack.compose(
        "exec",
        "-T",
        "redis",
        "redis-cli",
        "--raw",
        "ZRANGE",
        index,
        "0",
        "-1",
        "WITHSCORES",
    )
    tokens = iter(raw.splitlines())
    online = {key: float(score) for key, score in zip(tokens, tokens, strict=True)}
    db = stack.databases["realtime"]
    rows = await db.fetch(
        "SELECT account_id, extract(epoch from last_seen_at) epoch FROM account_presence"
    )
    seen = {str(r["account_id"]): float(r["epoch"]) for r in rows}
    now = float(await db.fetchval("SELECT extract(epoch from clock_timestamp())"))
    return {
        "redis": len(online),
        "stored": len(seen),
        "stale": sum(now - ts >= 30 for ts in online.values()),
        "missing_or_stale": sum(seen.get(key, 0) <= now - 30 for key in online),
    }


async def prepare_large(stack):
    rows = await stack.databases["identity"].fetch(
        "SELECT id FROM accounts WHERE login BETWEEN 'load0300' AND 'load0498'"
    )
    if len(rows) != 199:
        raise RuntimeError("Missing large snapshot peers")
    await stack.databases["realtime"].execute(
        "INSERT INTO account_presence SELECT unnest($1::uuid[]), now()-interval '1 day'",
        [row["id"] for row in rows],
    )


async def sample_db(conn):
    return dict(
        await conn.fetchrow("""
        SELECT xact_commit+xact_rollback AS transactions,
               (pg_current_wal_insert_lsn()-'0/0'::pg_lsn)::bigint AS wal_bytes
        FROM pg_stat_database WHERE datname=current_database()""")
    )


def io_delta(before, after):
    return {k: after[k] - before[k] for k in ("reads", "read_ms", "writes", "write_ms", "io_ms")}


async def request(phase, seconds=0, **kwargs):
    return await remote_load.request(
        "presence", dict(phase=phase, seconds=seconds, **kwargs), budget=seconds + 120
    )


class PresenceProbe:
    """Read allow-listed Go Realtime counters and return successive window deltas."""

    fields = ("connect", "renew", "disconnect", "failed", "requested", "renewed")

    def __init__(self, client):
        self.client = client
        self.previous = dict.fromkeys(self.fields, 0)

    async def sample(self):
        # A renewal increments requested before making the RPC. Try to avoid
        # splitting one batch across two windows while it is in flight.
        for attempt in range(6):
            raw = (await self.client.get("/internal/stats")).raise_for_status().json()
            if not isinstance(raw, dict):
                raise RuntimeError("Invalid Realtime Presence counters")
            row = {name: raw.get("presence_" + name) for name in self.fields}
            if any(type(n) is not int or n < 0 for n in row.values()):
                raise RuntimeError("Invalid Realtime Presence counters")
            delta = session_metrics.delta(self.previous, row)
            if delta["requested"] <= delta["renewed"] or delta["failed"] or attempt == 5:
                break
            await asyncio.sleep(0.02)
        self.previous = row
        return delta


def rpc_errors(rpc):
    problems = {}
    for key in ("failed", "queue_full", "refused"):
        if rpc.get(key):
            problems[key] = rpc[key]
    difference = rpc.get("requested", 0) - rpc.get("renewed", 0)
    if difference:
        problems["lost_renewals"] = difference
    return problems


def errors(result, phase, count, enabled):
    rpc = result["rpc"]
    problems = dict(result.get("errors", {})) | rpc_errors(rpc)
    for key, value in rpc_errors(result.get("between", {})).items():
        problems["between_" + key] = value
    if phase in ("connect", "stable", "mixed", "transition", "large"):
        if result["wss"] != count:
            problems["wss"] = result["wss"]
        if enabled:
            expected = {"online": min(count, 100)}
            if count > 100:
                expected["empty"] = count - 100
            if result["states"] != expected:
                problems["snapshots"] = 1
            if phase == "stable":
                # Check heartbeats per socket at the generator. Go reports
                # confirmed renewals as an aggregate across all sockets.
                turns = result["seconds"] // 12
                confirmed = rpc.get("renewed", 0)
                if result["distinct_ping"] != count or abs(confirmed - result["pongs"]) > count:
                    problems["unconfirmed"] = 1
                if result["minimum_pongs"] < max(1, turns - 1):
                    problems["slow_heartbeat"] = 1
                if rpc["connect"]:
                    problems["reregistered"] = 1
                required = count * (result["seconds"] // 60)
                if (
                    required
                    and min(
                        result["read_reasons"].get("periodic", 0),
                        result["operations"].get("presence", {}).get("200", 0),
                    )
                    < required * 0.95
                ):
                    problems["missing_reads"] = 1
            if (
                phase == "large"
                and result["milliseconds"].get("large", {}).get("n") != result["seconds"] * 2
            ):
                problems["incomplete_large"] = 1
            if (
                phase == "mixed"
                and result["milliseconds"].get("schedule", {}).get("p95", 0) > 1000 / result["rate"]
            ):
                problems["generator_lag"] = 1
            for key, value in result["visits"].items():
                if (
                    key == "redis"
                    and value != count
                    or key in ("stale", "missing_or_stale")
                    and value
                ):
                    problems[key] = value
        elif any(rpc.values()) or result.get("pongs") or result.get("signals"):
            problems["legacy_heartbeat"] = 1
    return problems


async def drain(stack):
    async with asyncio.timeout(100):
        return await stack.drain()


async def measure(
    stack,
    snapshot,
    probe,
    windows,
    name,
    phase,
    seconds,
    count=300,
    enabled=True,
    **options,
):
    print("Window", name, flush=True)
    conn = stack.databases["realtime"]
    disk = stack.storage_meta["volumes"]["physical"]
    if phase == "large":
        await request("prepare_large")
        await prepare_large(stack)
    start_db = await sample_db(conn)
    between = await probe.sample()
    before, _ = await snapshot()
    io = diskstats()[disk]
    begin = monotonic()
    stop = asyncio.Event()

    async def periodic():
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), 10)
            except TimeoutError:
                await snapshot(cpu_only=True)

    async with host_window() as host, asyncio.TaskGroup() as tasks:
        tasks.create_task(periodic())
        try:
            if phase == "idle":
                await asyncio.sleep(seconds)
                result = {"phase": "idle", "wss": 0}
            else:
                result = await request(phase, seconds, count=count, presence=enabled, **options)
        finally:
            stop.set()
    after, mem = await snapshot()
    duration = monotonic() - begin
    io_result = io_delta(io, diskstats()[disk])
    end_db = await sample_db(conn)
    rpc = await probe.sample()
    cpu = cpu_metrics(before, after, 0)
    result.update(
        duration_s=round(duration, 3),
        seconds=seconds,
        rate=options.get("rate"),
        between=between,
        rpc=rpc,
        host=host,
        io=io_result,
        database={k: end_db[k] - v for k, v in start_db.items()},
        pss=mem["stack_pss"],
        cpu_s=cpu["seconds"] | {"stack": cpu["stack_seconds"]},
    )
    windows[name] = result
    if phase == "mixed":
        result["queues"] = await drain(stack)
        drained = cpu_metrics(before, (await snapshot(cpu_only=True))[0], 0)
        result["drained_cpu_s"] = drained["seconds"] | {"stack": drained["stack_seconds"]}
    if phase != "idle":
        result["visits"] = await visits(stack)
    result["errors"] = errors(result, phase, count, enabled)
    print(
        "Completed",
        name,
        "errors",
        result["errors"],
        "renewed",
        rpc.get("renewed", 0),
        "PSS",
        mem["stack_pss"]["services"]["presence"]["end_mib"],
        flush=True,
    )
    await host_guard.check(stack, stack.reference_state, result)
    return result


async def benchmark(series, report):
    async with environment(
        None,
        storage=True,
        guard_simplechat=True,
        storage_topology="shared",
        inbox_mode="v1",
        presence_probe=True,
        offline_arm64=report["offline_arm64"],
        transcription=series == "transcription",
    ) as (chat, data, tls, endpoint, stack):
        if (
            stack.read_mode != "both"
            or stack.session_mode != "go"
            or stack.profile_owner != "profile"
        ):
            raise ValueError("Unexpected session, profile or chat configuration")
        windows = report["windows"]
        report.update(
            presence=stack.presence_metadata,
            storage=stack.storage_meta,
            owner=stack.env["SIMPLECHAT_PRESENCE_SESSION_OWNER"],
            python_source=stack.source,
            session=stack.session_metadata,
        )
        report["rtt_ms"] = await remote_load.initialize(stack, endpoint, data, [])
        report["clock"] = await remote_load.clock_offset()
        seed = await request("seed", 10)
        report["seed"] = seed
        if (
            seed["errors"]
            or seed["accepted"] != 50
            or await chat.fetchval("SELECT count(*) FROM messages") != BASE_MESSAGES + 50
        ):
            raise RuntimeError("Missing seed pair")
        report["drain"] = await drain(stack)
        if series == "transcription":
            from tinyasr.integration import prepare

            await prepare(stack, report)

        port = await stack.port("realtime", 8000)
        async with (
            httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}",
                headers={"X-Internal-Token": stack.env["SIMPLECHAT_INTERNAL_TOKEN"]},
                trust_env=False,
            ) as counters,
            observers(stack, memory_roles=("presence", "realtime")) as snapshot,
        ):
            probe = PresenceProbe(counters)

            async def window(name, phase, seconds, **kwargs):
                kwargs.setdefault("count", report["connections"])
                r = await measure(stack, snapshot, probe, windows, name, phase, seconds, **kwargs)
                # Retain soft failures (including cancelled registrations) in
                # the final verdict. A smaller socket population invalidates
                # the offered load for every subsequent phase.
                if phase != "idle" and r["wss"] != kwargs["count"]:
                    raise RuntimeError(f"Presence verification failed in {name}")
                return r

            if series == "transcription":
                from tinyasr.integration import integrated

                async with httpx.AsyncClient(
                    base_url=f"https://{endpoint}/v1/", verify=tls, trust_env=False, timeout=10
                ) as client:
                    await integrated(window, report, stack, chat, data, client, close_and_check)
                return

            if series == "asr":
                from tinyasr.contend import paired

                await paired(window, report)
                return await close_and_check(chat, report)

            if series == "scout":
                for count in (50, 100):
                    await window(f"connect{count}", "connect", 10, count=count)
                    await window(f"stable{count}", "stable", 21, count=count)
            else:
                await asyncio.sleep(30)
                await window("idle", "idle", 90)
            if series == "control":
                await window("legacy_connect", "connect", 60, enabled=False)
                await window("legacy", "stable", 60, enabled=False)
                await request("close")
                await asyncio.sleep(5)
            await window("connect", "connect", 60 if series != "scout" else 40)
            start = await session_metrics.counters(stack)
            stable = await window("stable", "stable", 180 if series == "main" else 65)
            counts = session_metrics.delta(start, await session_metrics.counters(stack))
            stable["resolver"] = counts
            key = "resolve" if report["owner"] == "session" else "identity_resolve"
            if counts[key] < stable["operations"].get("presence", {}).get("200", 0):
                raise RuntimeError("Missing session resolutions")
            if series == "control":
                await window("large", "large", 60)
            else:
                rates = [5, 10] if series == "scout" else [10 if series == "fast" else 5]
                for rate in rates:
                    mixed = await window(
                        f"mixed{rate}",
                        "mixed",
                        15 if series == "scout" else 60,
                        rate=rate,
                    )
                    if mixed["errors"]:
                        break
                if series != "fast":
                    await window("transition", "transition", 60)
                if series == "main":
                    await window("large", "large", 60)
            await close_and_check(chat, report)


async def close_and_check(chat, report):
    report["close"] = await request("close")
    mixed = (item for item in report["windows"].values() if item["phase"] == "mixed")
    expected = (
        BASE_MESSAGES + 50 + report.get("voice_count", 0) + sum(item["accepted"] for item in mixed)
    )
    if await chat.fetchval("SELECT count(*) FROM messages") != expected:
        raise RuntimeError("Message count mismatch")


async def coordinate(args):
    async with remote_load.coordinator_guard():
        report = {
            "series": args.series,
            "windows": {},
            "complete": False,
            "offline_arm64": args.offline_arm64,
            "connections": args.connections,
        }
        try:
            # On the Pi, building the offline stack and seeding history can take
            # seven minutes alone. Leave room for all four windows and cleanup.
            budget = {"asr": 1500, "transcription": 3600}.get(args.series)
            async with asyncio.timeout(budget):
                await benchmark(args.series, report)
            report["metrics"] = {name: metrics(w) for name, w in report["windows"].items()}
            report["complete"] = True
        except Exception as exc:  # noqa: BLE001 - preserve partial results after teardown
            report["error"] = type(exc).__name__
            traceback.print_exc(file=sys.stderr)
        report["passed"] = (
            report["complete"]
            and not any(w["errors"] for w in report["windows"].values())
            and not report.get("close", {}).get("errors")
        )
        args.output.write_text(json.dumps(report, indent=2) + "\n")
        print(remote_load.PREFIX + json.dumps(["report", report]), flush=True)
        return 0 if report["passed"] else 1


def run(args):
    args.output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    failed = []
    for series in args.series:
        for i in [args.block] if args.block else range(1, SERIES[series] + 1):
            dest = args.output_dir / f"{series}{i}.json"
            if dest.exists():
                raise FileExistsError(dest)
            print("Starting", dest.stem, flush=True)
            env = dict(
                os.environ,
                LOAD_SESSION="go",
                LOAD_CHAT_WORKERS="1",
                LOAD_CHAT_SEND_CONCURRENCY="4",
                LOAD_CHAT_READ="both",
                LOAD_PROFILE_OWNER="profile",
                LOAD_PROFILE_SESSION_OWNER="session",
                LOAD_PRESENCE_SESSION_OWNER="identity" if series == "control" else "session",
            )
            child = subprocess.run(
                [
                    sys.executable,
                    "-u",
                    str(Path(__file__).with_name("remote_load.py")),
                    "--ssh",
                    args.ssh,
                    "--root",
                    args.root,
                    "--python",
                    args.python,
                    "--presence-pilot",
                    "--connections",
                    str(args.connections),
                    *(["--offline-arm64"] if args.offline_arm64 else []),
                    "--series",
                    series,
                    "--output",
                    str(dest),
                ],
                env=env,
                check=False,
            )
            report = json.loads(dest.read_text()) if dest.is_file() else {}
            if not report.get("complete"):
                raise RuntimeError(f"Incomplete {dest.stem}. Inspect before continuing.")
            if (
                report["presence"]["impl"] != "go"
                or report["owner"] != env["LOAD_PRESENCE_SESSION_OWNER"]
                or report["connections"] != args.connections
                or report["series"] != series
            ):
                raise RuntimeError(f"Unexpected configuration in {dest.stem}")
            if child.returncode or not report["passed"]:
                failed.append(dest.stem)
                if not args.record_errors:
                    raise RuntimeError(f"Failed {dest.stem}. Inspect before continuing.")
    if failed:
        print("Failed workloads:", ", ".join(failed), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline-arm64", action="store_true")
    parser.add_argument(
        "--connections",
        type=int,
        choices=(102, 300),
        default=300,
        help="102 keeps all 50 direct pairs plus the two group delivery endpoints",
    )
    if "--remote-generator" in sys.argv:
        parser.add_argument("--remote-generator", action="store_true")
        parser.add_argument("--output", type=Path, required=True)
        parser.add_argument("--series", choices=(*SERIES, "asr", "transcription"), required=True)
        sys.exit(asyncio.run(coordinate(parser.parse_args())))
    parser.add_argument("--ssh", required=True)
    parser.add_argument("--root", required=True)
    parser.add_argument("--python", default="backend/.venv/bin/python")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--series", nargs="+", choices=SERIES, required=True)
    parser.add_argument("--block", type=int)
    parser.add_argument(
        "--record-errors",
        action="store_true",
        help="Continue diagnostic runs after a completed but failed workload. "
        "A failed guard or truncated run always stops the series.",
    )
    args = parser.parse_args()
    if "scout" in args.series and args.connections != 300:
        parser.error("The scout always probes 50, 100, 300 connections")
    if args.block is not None and (
        len(args.series) != 1 or not 1 <= args.block <= SERIES[args.series[0]]
    ):
        parser.error("Choose one valid block")
    sys.exit(run(args))

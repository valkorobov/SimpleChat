"""One guarded Raspberry Pi project per Go Realtime run. Start this script on the Mac."""

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import traceback
from pathlib import Path
from time import monotonic

import host_guard
import remote_load
import session_metrics
from fixture import BACKEND, environment
from presence_pilot import BASE_MESSAGES, drain, io_delta, visits
from read_metrics import cpu_metrics, host_window, observers
from storage_probe import diskstats

ROLES = ("realtime", "identity", "session")
PHASES = ("scout", "legacy", "main", "fast", "reconnect")


async def request(phase, seconds=0, **options):
    return await remote_load.request(
        "realtime", dict(phase=phase, seconds=seconds, **options), budget=seconds + 150
    )


async def database(stack):
    rows = await stack.databases["chat"].fetch("""
      SELECT datname, xact_commit + xact_rollback AS transactions,
             (pg_current_wal_insert_lsn()-'0/0'::pg_lsn)::bigint AS wal
        FROM pg_stat_database
        WHERE datname IN ('identity_db','realtime_db','chat_db')""")
    if len(rows) != 3:
        raise RuntimeError("Missing pilot database")
    return {r["datname"]: r["transactions"] for r in rows} | {"wal_bytes": rows[0]["wal"]}


def validate_window(result, count, enabled):
    problems = dict(result["errors"])
    rpc = result["rpc"]
    for field in (
        "overflow",
        "presence_failed",
        "active_failures",
        "consume_failures",
        "readers_failures",
        "close_1008",
        "close_1013",
    ):
        if value := rpc["realtime_" + field]:
            problems[field] = value
    phase = result["phase"]
    if result["wss"] != count:
        problems["missing_wss"] = count - result["wss"]
    if phase == "idle":
        return problems
    if not rpc["realtime_active"] or not rpc["session_active"]:
        problems["no_active"] = 1
    if phase in ("connect", "reconnect"):
        if not rpc["identity_consume"] or not rpc["realtime_consume"]:
            problems["no_consume"] = 1
    if phase == "mixed":
        if result["milliseconds"].get("schedule", {}).get("p95", 0) > 1000 / result["rate"]:
            problems["generator_lag"] = 1
        if result["delivered"] != result["accepted"]:
            problems["incomplete_delivery"] = 1
    if phase in ("stable", "mixed") and result["minimum_live"] < count:
        problems["population_changed"] = 1
    if not enabled:
        if result["signals"] or result["pongs"] or rpc["realtime_presence_connect"]:
            problems["unexpected_presence"] = 1
        return problems
    expected = {"online": min(count, 100)}
    if count > 100:
        expected["empty"] = count - 100
    if result["states"] != expected:
        problems["wrong_snapshots"] = 1
    seen = result["visits"]
    if seen["redis"] != count or seen["stale"] or seen["missing_or_stale"]:
        problems["stale_visits"] = 1
    if phase == "stable":
        if result["distinct_ping"] != count or rpc["realtime_presence_connect"]:
            problems["heartbeat"] = 1
        if abs(rpc["realtime_presence_renewed"] - result["pongs"]) > count:
            problems["lost_renewals"] = 1
        if result["read_reasons"].get("periodic", 0) < count * (result["seconds"] // 60):
            problems["missing_periodic"] = 1
        if rpc["realtime_active_checks"] < max(1, result["seconds"] // 2 - 2) * count * 0.9:
            problems["slow_checks"] = 1
    return problems


async def measure(stack, snapshot, windows, name, phase, seconds, count, enabled, rate=None):
    print("Window", name, count, flush=True)
    physical = stack.storage_meta["volumes"]["physical"]
    start_db = await database(stack)
    start_rpc = await session_metrics.realtime_counters(stack)
    before, _ = await snapshot()
    io = diskstats()[physical]
    start = monotonic()
    stop = asyncio.Event()

    async def periodic():
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), 10)
            except TimeoutError:
                await snapshot(cpu_only=True)

    async with host_window() as host, asyncio.TaskGroup() as jobs:
        jobs.create_task(periodic())
        try:
            if phase == "idle":
                await asyncio.sleep(seconds)
                result = {"phase": "idle", "wss": 0, "wss_seconds": 0, "errors": {}}
            else:
                result = await request(phase, seconds, count=count, rate=rate, presence=enabled)
        finally:
            stop.set()
    after, memory = await snapshot()
    duration = monotonic() - start
    io_result = io_delta(io, diskstats()[physical])
    rpc = session_metrics.delta(start_rpc, await session_metrics.realtime_counters(stack))
    cpu = cpu_metrics(before, after, 0)
    owner = stack.realtime_metadata["owner"]
    result.update(
        duration_s=round(duration, 3),
        seconds=seconds,
        requested=count,
        rate=rate,
        presence=enabled,
        owner=owner,
        rpc=rpc,
        io=io_result,
        host=host,
        cpu_s=cpu["seconds"] | {"stack": cpu["stack_seconds"]},
        pss=memory["stack_pss"],
        database=session_metrics.delta(start_db, await database(stack)),
    )
    windows[name] = result
    result["sent_minus_received"] = session_metrics.check_realtime_routing(rpc)
    await host_guard.check(stack, stack.reference_state, result)
    if phase != "idle" and enabled:
        result["visits"] = await visits(stack)
    if phase == "mixed":
        result["queues"] = await drain(stack)
        drained = cpu_metrics(before, (await snapshot(cpu_only=True))[0], 0)
        result["drained_cpu_s"] = drained["seconds"] | {"stack": drained["stack_seconds"]}
        result["until_empty_s"] = round(monotonic() - start, 3)
    result["errors"] = validate_window(result, count, enabled)
    print("Finished", name, result["wss"], result["errors"], flush=True)
    return result["wss"] == count and result.get("first_loss_s") is None


async def benchmark(args, report):
    async with environment(
        None,
        storage=True,
        guard_simplechat=True,
        storage_topology="shared",
        realtime_probe=True,
        inbox_mode="v1",
        offline_arm64=args.offline_arm64,
    ) as (chat, data, _, endpoint, stack):
        if not (
            stack.session_mode == "go"
            and stack.read_mode == "both"
            and stack.chat_workers == 1
            and stack.send_concurrency == 4
            and stack.profile_owner == "profile"
            and stack.env["SIMPLECHAT_PRESENCE_SESSION_OWNER"] == "session"
            and stack.env["SIMPLECHAT_PROFILE_SESSION_OWNER"] == "session"
        ):
            raise RuntimeError("Unexpected pilot routes")
        report.update(
            session=stack.session_metadata,
            realtime=stack.realtime_metadata,
            storage=stack.storage_meta,
            python_source=stack.source,
            presence=stack.presence_metadata,
        )
        if args.offline_arm64:
            for service, digest in stack.storage_meta["binary_sha256"].items():
                if hashlib.sha256((BACKEND / "arm64" / service).read_bytes()).hexdigest() != digest:
                    raise RuntimeError("Unexpected pilot executable: " + service)
        report["rtt_ms"] = await remote_load.initialize(stack, endpoint, data, [])
        report["clock"] = await remote_load.clock_offset()
        seed = report["seed"] = await request("seed", 10)
        if seed["errors"] or seed["accepted"] != 50:
            raise RuntimeError("Failed to prepare all 50 direct pairs")
        report["drain"] = await drain(stack)
        baseline = await session_metrics.realtime_counters(stack)
        async with observers(stack, memory_roles=ROLES) as snapshot:

            async def window(phase, seconds, count=args.connections, name=None, rate=None):
                return await measure(
                    stack,
                    snapshot,
                    report["windows"],
                    name or phase,
                    phase,
                    seconds,
                    count,
                    args.series != "legacy",
                    rate,
                )

            if args.series in ("scout", "legacy"):
                for count, ramp in ((50, 10), (100, 10), (300, 40)):
                    if not await window("connect", ramp, count, f"connect{count}"):
                        break
                    if not await window(
                        "stable", 65 if count == 300 else 21, count, f"stable{count}"
                    ):
                        break
                    if args.series == "scout" and not await window(
                        "mixed", 15, count, f"mixed{count}", 5
                    ):
                        break
            else:
                if args.series == "main":
                    await asyncio.sleep(30)
                    await window("idle", 90, 0)
                if await window("connect", 60):
                    if args.series == "reconnect":
                        await window("reconnect", 1)
                    elif await window("stable", 180 if args.series == "main" else 65):
                        if (
                            await window("mixed", 60, rate=10 if args.series == "fast" else 5)
                            and args.series == "main"
                        ):
                            await window("transition", 60)
            report["close"] = await request("close")
            final = session_metrics.delta(baseline, await session_metrics.realtime_counters(stack))
            report["routes"] = session_metrics.check_realtime_routing(final)
        writes = sum(w["accepted"] for w in report["windows"].values() if w["phase"] == "mixed")
        actual = await chat.fetchval("SELECT count(*) FROM messages")
        report["extra_rows"] = actual - BASE_MESSAGES - 50 - writes
        report["complete"] = True


async def coordinate(args):
    async with remote_load.coordinator_guard():
        report = {
            "series": args.series,
            "connections": args.connections,
            "windows": {},
            "complete": False,
            "offline_arm64": args.offline_arm64,
        }
        try:
            async with asyncio.timeout(1800):
                await benchmark(args, report)
        except Exception as exc:  # noqa: BLE001 - keep partial data on failure
            report["complete"] = False
            report["error"] = type(exc).__name__
            traceback.print_exc(file=sys.stderr)
        report["passed"] = report["complete"] and not (
            report["extra_rows"]
            or report["close"]["errors"]
            or any(w["errors"] for w in report["windows"].values())
        )
        args.output.write_text(json.dumps(report, indent=2) + "\n")
        print(remote_load.PREFIX + json.dumps(["report", report]), flush=True)
        return 0 if report["passed"] else 1


def run(args):
    args.output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = dict(
        os.environ,
        LOAD_SESSION="go",
        LOAD_CHAT_WORKERS="1",
        LOAD_CHAT_SEND_CONCURRENCY="4",
        LOAD_CHAT_READ="both",
        LOAD_PROFILE_OWNER="profile",
        LOAD_PROFILE_SESSION_OWNER="session",
        LOAD_PRESENCE_SESSION_OWNER="session",
    )
    failed = []
    for number in (
        [args.block] if args.block else range(1, 7 if args.series in ("main", "fast") else 2)
    ):
        name = f"{args.series}{args.connections}-{number}"
        dest = args.output_dir / (name + ".json")
        if dest.exists():
            raise FileExistsError(dest)
        print("Starting", name, flush=True)
        result = subprocess.run(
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
                "--realtime-pilot",
                "--connections",
                str(args.connections),
                "--series",
                args.series,
                *(["--offline-arm64"] if args.offline_arm64 else []),
                "--output",
                str(dest),
            ],
            env=env,
            check=False,
        )
        report = json.loads(dest.read_text()) if dest.is_file() else {}
        if not (
            report.get("complete")
            and report["storage"]["cleaned"]
            and report["storage"]["reference_unchanged"]
            and report["realtime"]["impl"] == "go"
            and report["realtime"]["owner"] == "session"
        ):
            raise RuntimeError("Incomplete run or safety stop; inspect " + name)
        if result.returncode or not report["passed"]:
            failed.append(name)
            if not args.record_errors:
                raise RuntimeError("Failed workload; inspect " + name)
    if failed:
        print("Failed workloads", failed, file=sys.stderr)
    return int(bool(failed))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--series", choices=PHASES, required=True)
    parser.add_argument("--connections", type=int, choices=(102, 300), default=300)
    parser.add_argument("--offline-arm64", action="store_true")
    if "--remote-generator" in sys.argv:
        parser.add_argument("--remote-generator", action="store_true")
        parser.add_argument("--output", type=Path, required=True)
        sys.exit(asyncio.run(coordinate(parser.parse_args())))
    parser.add_argument("--ssh", required=True)
    parser.add_argument("--root", required=True)
    parser.add_argument("--python", default="backend/.venv/bin/python")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--block", type=int, choices=range(1, 7))
    parser.add_argument("--record-errors", action="store_true")
    args = parser.parse_args()
    if args.series in ("scout", "legacy") and args.connections != 300:
        parser.error("The ramp always targets 300 sockets")
    sys.exit(run(args))

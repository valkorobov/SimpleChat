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

import access_metrics
import host_guard
import pilot_setup
import remote_load
import session_metrics
from fixture import BACKEND, environment
from presence_pilot import BASE_MESSAGES, drain, io_delta, prepare_large, visits
from read_metrics import cpu_metrics, host_window, observers
from storage_probe import diskstats

ROLES = ("realtime", "identity", "session")
PHASES = ("scout", "legacy", "main", "fast", "reconnect", "control", "features")


def stages(series, connections):
    """Name -> (phase, seconds, sockets, messages per second)."""
    windows = {}
    if series in ("scout", "legacy"):
        for count, ramp in ((50, 10), (100, 10), (300, 40)):
            if count > connections:
                break
            windows[f"connect{count}"] = ("connect", ramp, count, None)
            windows[f"stable{count}"] = ("stable", 65 if count == 300 else 21, count, None)
            if series == "scout":
                windows[f"mixed{count}"] = ("mixed", 15, count, 5)
        return windows
    if series == "main":
        windows["idle"] = ("idle", 90, 0, None)
    windows["connect"] = ("connect", 25 if series == "control" else 60, connections, None)
    if series == "reconnect":
        windows["reconnect"] = ("reconnect", 1, connections, None)
    elif series == "features":
        windows["typing"] = ("typing", 60, connections, None)
        windows["large"] = ("large", 60, connections, None)
    else:
        seconds = {"main": 180, "control": 25, "fast": 65}[series]
        windows["stable"] = ("stable", seconds, connections, None)
        windows["mixed"] = (
            "mixed",
            15 if series == "control" else 60,
            connections,
            10 if series == "fast" else 5,
        )
        if series == "main":
            windows["transition"] = ("transition", 60, connections, None)
    return windows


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
    if phase in ("connect", "reconnect") and (
        not rpc["identity_consume"] or not rpc["realtime_consume"]
    ):
        problems["no_consume"] = 1
    if phase == "mixed":
        if result["milliseconds"].get("schedule", {}).get("p95", 0) > 1000 / result["rate"]:
            problems["generator_lag"] = 1
        if result["delivered"] != result["accepted"]:
            problems["incomplete_delivery"] = 1
    if phase in ("stable", "mixed", "typing", "large") and result["minimum_live"] < count:
        problems["population_changed"] = 1
    if (
        phase == "large"
        and result["milliseconds"].get("large", {}).get("n") != result["seconds"] * 2
    ):
        problems["incomplete_large"] = 1
    if phase == "typing":
        for key in ("typing_start", "typing_stop"):
            if result["milliseconds"].get(key, {}).get("n") != 50:
                problems["incomplete_" + key] = 1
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
    if phase == "large":
        await request("prepare_large")
        await prepare_large(stack)
    if stack.access_probe:
        start_access = await access_metrics.counters(stack)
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
                result = await request(
                    phase,
                    seconds,
                    count=count,
                    rate=rate,
                    presence=enabled,
                    typing=stack.env.get("SIMPLECHAT_TYPING") == "1",
                )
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
    if stack.access_probe:
        counts = session_metrics.delta(start_access, await access_metrics.counters(stack))
        differences, problems = access_metrics.routing(counts, stack.access_owner, phase)
        result.update(access=counts, access_sent_minus_received=differences)
        result["errors"].update(problems)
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
    return (
        result["wss"] == count
        and result.get("first_loss_s") is None
        and not (stack.access_probe and result["errors"])
    )


async def benchmark(args, report):
    setup = pilot_setup.Preparation(
        report, batch_size=args.seed_batch_size, rate=args.seed_rate, preflight=args.preflight_only
    )
    async with environment(
        None,
        storage=True,
        setup=setup,
        storage_record=report.setdefault("storage", {}),
        guard_simplechat=True,
        storage_topology="shared",
        realtime_probe=True,
        access_probe=args.access,
        typing=args.series == "features",
        inbox_mode="v1",
        offline_arm64=args.offline_arm64,
    ) as (chat, data, _, endpoint, stack):
        if not args.preflight_only:
            await exercise(args, report, setup, stack, chat, data, endpoint)
    report["complete"] = True
    report.pop("stage", None)


def executable_digest(service):
    with (BACKEND / "arm64" / service).open("rb") as binary:
        return hashlib.file_digest(binary, "sha256").hexdigest()


async def exercise(args, report, setup, stack, chat, data, endpoint):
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
        python_source=stack.source,
        presence=stack.presence_metadata,
    )
    if args.access:
        report.update(access_owner=stack.access_owner, pool_limits=stack.pool_limits)
    if args.offline_arm64:
        setup.stage("verify_executables")
        for service, digest in stack.storage_meta["binary_sha256"].items():
            if await asyncio.to_thread(executable_digest, service) != digest:
                raise RuntimeError("Unexpected pilot executable: " + service)
    if setup.data.get("verified") != pilot_setup.PROFILE:
        raise RuntimeError("Pilot data verification failed")
    await setup.settle("after_seed")
    if args.setup_only:
        return
    schedule = stages(args.series, args.connections)
    required = sum(seconds for _, seconds, _, _ in schedule.values()) + 120
    if args.series == "main":
        required += 30
    setup.stage("initialize")
    identity = stack.databases["identity"]
    await setup.require_time(identity, required + 180)
    report["rtt_ms"] = await remote_load.initialize(stack, endpoint, data, [])
    report["clock"] = await remote_load.clock_offset()
    setup.stage("seed_pairs")
    seed = report["seed"] = await request("seed", 10)
    if seed["errors"] or seed["accepted"] != 50:
        raise RuntimeError("Failed to prepare all 50 direct pairs")
    setup.stage("drain_seed")
    report["drain"] = await drain(stack)
    actual = await chat.fetchval("SELECT count(*) FROM messages")
    setup.data["messages_before_load"] = actual
    if actual != BASE_MESSAGES + 50:
        raise RuntimeError("Unexpected message count after seeding direct pairs")
    await setup.settle("before_load")
    await setup.require_time(identity, required)
    baseline = await session_metrics.realtime_counters(stack)
    if args.access:
        access_before = await access_metrics.counters(stack)
    roles = access_metrics.ROLES if args.access else ROLES
    async with observers(stack, memory_roles=roles) as snapshot:
        if args.series == "main":
            setup.stage("warmup")
            await asyncio.sleep(30)
            required -= 30
        for name, (phase, seconds, count, rate) in schedule.items():
            setup.stage(name)
            setup.check_budget(required)
            required -= seconds
            if not await measure(
                stack,
                snapshot,
                report["windows"],
                name,
                phase,
                seconds,
                count,
                args.series != "legacy",
                rate,
            ):
                break
        setup.stage("close")
        report["close"] = await request("close")
        if args.access:
            setup.stage("drain_final")
            report["final_queues"] = await drain(stack)
            counts = session_metrics.delta(access_before, await access_metrics.counters(stack))
            differences, errors = access_metrics.routing(counts, stack.access_owner, "final")
            report.update(
                access=counts, access_sent_minus_received=differences, access_errors=errors
            )
        final = session_metrics.delta(baseline, await session_metrics.realtime_counters(stack))
        report["routes"] = session_metrics.check_realtime_routing(final)
    writes = sum(w["accepted"] for w in report["windows"].values() if w["phase"] == "mixed")
    actual = await chat.fetchval("SELECT count(*) FROM messages")
    report["extra_rows"] = actual - BASE_MESSAGES - 50 - writes


async def coordinate(args):
    async with remote_load.coordinator_guard():
        mode = (
            "preflight-only"
            if args.preflight_only
            else "setup-only"
            if args.setup_only
            else "workload"
        )
        report = {
            "mode": mode,
            "series": args.series,
            "connections": args.connections,
            "windows": {},
            "complete": False,
            "passed": False,
            "offline_arm64": args.offline_arm64,
        }
        try:
            async with asyncio.timeout(pilot_setup.RUN_BUDGET):
                await benchmark(args, report)
            storage = report["storage"]
            report["passed"] = bool(
                report["complete"]
                and storage.get("cleaned")
                and storage.get("reference_unchanged")
                and not storage.get("safety_stop")
                and (not args.preflight_only or storage["io"]["stable"])
                and (
                    mode != "workload"
                    or not (
                        report["extra_rows"]
                        or report["close"]["errors"]
                        or report.get("access_errors")
                        or set(report["windows"]) != stages(args.series, args.connections).keys()
                        or any(w["errors"] for w in report["windows"].values())
                    )
                )
            )
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001 - preserve partial data
            report["complete"] = False
            report["error"] = type(exc).__name__
            if isinstance(exc, asyncio.CancelledError):
                raise
            traceback.print_exc(file=sys.stderr)
        finally:
            if not report["complete"]:
                remote_load.abort_traffic()
                stop = report.get("storage", {}).get("safety_stop", {})
                report["stage"] = (
                    stop.get("stage")
                    or report.get("preparation", {}).get("interrupted_at")
                    or report.get("stage", "preflight")
                )
            remote_load.write_report(args.output, report)
        print(remote_load.PREFIX + json.dumps(["report", report]), flush=True)
        return 0 if report["passed"] else 1


def jobs(args):
    if getattr(args, "preflight_only", False):
        yield "preflight-only", "chat"
        return
    if getattr(args, "setup_only", False):
        owner = args.access_owner or "chat"
        yield "setup-only-B" if owner == "chat-read" else "setup-only-A", owner
        return
    if args.access:
        number = args.block or 1
        owners = {"A": "chat", "B": "chat-read"}
        for variant in "AB" if number % 2 else "BA":
            owner = owners[variant]
            if not args.access_owner or args.access_owner == owner:
                yield f"access-{args.series}{args.connections}-{number}{variant}", owner
        return
    for number in (
        [args.block] if args.block else range(1, 7 if args.series in ("main", "fast") else 2)
    ):
        yield f"{args.series}{args.connections}-{number}", "chat"


def pilot_settings(owner):
    return {
        "LOAD_CHAT_ACCESS": owner,
        "LOAD_SESSION": "go",
        "LOAD_CHAT_WORKERS": "1",
        "LOAD_CHAT_SEND_CONCURRENCY": "4",
        "LOAD_CHAT_READ": "both",
        "LOAD_PROFILE_OWNER": "profile",
        "LOAD_PROFILE_SESSION_OWNER": "session",
        "LOAD_PRESENCE_SESSION_OWNER": "session",
    }


def run(args):
    args.output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    failed = []
    options = ["--seed-batch-size", str(args.seed_batch_size), "--seed-rate", str(args.seed_rate)]
    if args.preflight_only:
        options.append("--preflight-only")
    elif args.setup_only:
        options.append("--setup-only")
    else:
        options.extend(["--connections", str(args.connections), "--series", args.series])
    for name, owner in jobs(args):
        env = os.environ | pilot_settings(owner)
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
                *(["--access"] if args.access else []),
                *options,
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
            and not report["storage"].get("safety_stop")
            and (
                args.preflight_only
                or (
                    report["realtime"]["impl"] == "go"
                    and report["realtime"]["owner"] == "session"
                    and (not args.access or report.get("access_owner") == owner)
                )
            )
        ):
            raise RuntimeError("Incomplete run or safety stop; inspect " + name)
        if result.returncode or not report["passed"]:
            failed.append(name)
            if not args.record_errors:
                raise RuntimeError("Failed check or workload; inspect " + name)
    if failed:
        print("Failed workloads", failed, file=sys.stderr)
    return int(bool(failed))


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--series", choices=PHASES)
    mode.add_argument(
        "--preflight-only",
        action="store_true",
        help="Observe host for 60 s without creating a project",
    )
    mode.add_argument(
        "--setup-only", action="store_true", help="Verify one disposable project without traffic"
    )
    parser.add_argument("--seed-batch-size", type=int, default=pilot_setup.BATCH_SIZE)
    parser.add_argument("--seed-rate", type=int, default=pilot_setup.ROWS_PER_SECOND)
    parser.add_argument("--connections", type=int, choices=(50, 100, 102, 300))
    parser.add_argument("--offline-arm64", action="store_true")
    parser.add_argument(
        "--access", action="store_true", help="Compare Chat and Chat Read access RPC"
    )
    if "--remote-generator" in sys.argv:
        parser.add_argument("--remote-generator", action="store_true")
        parser.add_argument("--output", type=Path, required=True)
    else:
        parser.add_argument("--ssh", required=True)
        parser.add_argument("--root", required=True)
        parser.add_argument("--python", default="backend/.venv/bin/python")
        parser.add_argument("--output-dir", type=Path, required=True)
        parser.add_argument("--block", type=int, choices=range(1, 7))
        parser.add_argument(
            "--access-owner",
            choices=("chat", "chat-read"),
            help="Run just one side of an access pair",
        )
        parser.add_argument("--record-errors", action="store_true")
    args = parser.parse_args()
    if not (1 <= args.seed_batch_size <= 2000 and 1 <= args.seed_rate <= 5000):
        parser.error("Expected seed batch size 1..2000 and rate 1..5000")
    if args.preflight_only or args.setup_only:
        if (
            args.connections
            or getattr(args, "block", None)
            or getattr(args, "record_errors", False)
        ):
            parser.error("Diagnostic modes do not take workload options")
        if getattr(args, "access_owner", None) and (not args.access or args.preflight_only):
            parser.error("Selecting a diagnostic owner requires --access --setup-only")
        return args
    if args.access:
        limits = {"scout": (50, 100), "control": (102,), "legacy": ()}
        if args.connections not in limits.get(args.series, (102, 300)):
            parser.error(
                "Specify --connections 50/100 for scout, 102 for control, 102/300 otherwise"
            )
    else:
        args.connections = args.connections or 300
        if args.series in ("features", "control") or getattr(args, "access_owner", None):
            parser.error("This option requires --access")
        if args.connections < 102 or (
            args.series in ("scout", "legacy") and args.connections != 300
        ):
            parser.error("Expected 102/300 sockets or 300 for a Realtime ramp")
    return args


if __name__ == "__main__":
    args = arguments()
    sys.exit(
        asyncio.run(coordinate(args)) if getattr(args, "remote_generator", False) else run(args)
    )

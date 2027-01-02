"""Measure File Delivery and Chat without adding Python to the Go image."""

import asyncio
import json
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from time import perf_counter as clock

from idle import delta, host_memory

READER = "file-delivery"

# Match both IDs of PID 1. An image without a passwd entry for its numeric
# user would otherwise run docker exec --user UID with the wrong primary GID.
SERVICE_IDS = """
while read -r key real effective rest; do
    if [ "$key" = Uid: ]; then uid=$effective; fi
    if [ "$key" = Gid: ]; then gid=$effective; break; fi
done < /proc/1/status
echo "$uid:$gid"
"""

# Session diagnostics and storage topology windows share these reads. The existing
# per-container shell samples all service processes (including PostgreSQL
# backends). Docker exec and the PID-namespace observers have PPid 0.
STACK_PSS = """
sample_pss() {
    total=0
    for path in /proc/[0-9]*; do
        if [ "$path" != /proc/1 ]; then
            parent=
            while read -r key value rest; do
                if [ "$key" = PPid: ]; then parent=$value; break; fi
            done < "$path/status" || return 1
            test -n "$parent" || return 1
            if [ "$parent" = 0 ]; then continue; fi
        fi
        kib=
        while read -r key value rest; do
            if [ "$key" = Pss: ]; then kib=$value; break; fi
        done < "$path/smaps_rollup" || return 1
        test -n "$kib" || return 1
        total=$((total + kib))
    done
    echo "$total"
}
"""

# Keep a shell asleep on stdin in each cgroup. Start the entire set before
# measuring, so a sequence of docker exec calls doesn't dwarf a short phase.
CPU = """
read -r group < /proc/self/cgroup
test "$group" = '0::/'
echo ready
while read -r signal; do
    while read -r key value; do
        if [ "$key" = usage_usec ]; then
            echo "$value"
            break
        fi
    done < /sys/fs/cgroup/cpu.stat
    if [ "$signal" = pss ]; then
        # A short-lived backend may have exited after listing /proc.
        sample_pss 2>/dev/null || sample_pss 2>/dev/null || echo -1
    fi
done
"""

# The observer joins just the service's PID namespace, with no network or
# application credentials. Its CPU and memory are charged to a separate cgroup.
# With multiple Uvicorn workers PID 1 is their supervisor. Include its children.
MEMORY = """
import json, select, sys, time
from pathlib import Path

def kib(process, name, key):
    for line in (process / name).read_text().splitlines():
        if line.startswith(key + ":"):
            return int(line.split()[1])
    raise RuntimeError("Missing " + key)

def processes():
    root = Path("/proc/1")
    children = root / "task/1/children"
    ids = children.read_text().split() if children.exists() else []
    return [root, *(root.parent / pid for pid in ids)]

def mib(name, key):
    return round(sum(kib(p, name, key) for p in servers) / 1024, 2)

def pss():
    try:
        return mib("smaps_rollup", "Pss")
    except (OSError, RuntimeError):
        return None

print("ready", flush=True)
while signal := sys.stdin.readline():
    servers = processes()
    samples = [pss()]
    # Align periodic observations across PID namespaces on host monotonic
    # seconds. Do not add peaks occurring in unrelated intervals.
    by_second = {}
    slot = int(time.monotonic())
    start = peak = mib("status", "VmRSS")
    n = 1
    print("null", flush=True)
    while not select.select([sys.stdin], [], [], 0.05)[0]:
        peak = max(peak, mib("status", "VmRSS"))
        n += 1
        current = int(time.monotonic())
        if current > slot:
            slot = current
            samples.append(pss())
            by_second[slot] = samples[-1]
    if not sys.stdin.readline():
        break
    peak = max(peak, mib("status", "VmRSS"))
    if servers != processes():
        raise RuntimeError("Service processes changed during sampling")
    samples.append(pss())
    print(json.dumps({"start_mib": start, "peak_mib": peak, "samples": n + 1,
                      "pss_start_mib": samples[0], "pss_end_mib": samples[-1],
                      "pss_peak_mib": None if None in samples else max(samples),
                      "pss_by_second": by_second if signal == "pair\\n" else {},
                      "pss_samples": len(samples)}), flush=True)
"""


async def docker(stack, *args, **kwargs):
    return await asyncio.create_subprocess_exec(
        "docker", *args, env=stack.env, stdout=asyncio.subprocess.PIPE, **kwargs
    )


async def inspect(stack, *args):
    process = await docker(stack, *args)
    try:
        result, _ = await process.communicate()
    except asyncio.CancelledError:
        # A timed-out health probe must not leave a Docker client behind.
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.communicate()
        raise
    if process.returncode:
        raise RuntimeError("Cannot inspect the benchmark container or image")
    return result.decode().strip()


async def reader_metadata(stack):
    cid = await stack.compose("ps", "--status", "running", "-q", READER)
    image, _, impl = (
        await inspect(
            stack,
            "inspect",
            "--type",
            "container",
            "--format",
            '{{.Image}} {{index .Config.Labels "com.simplechat.file-delivery.impl"}}',
            cid,
        )
    ).partition(" ")
    if impl != "go":
        raise RuntimeError("Unexpected File Delivery implementation in benchmark")
    expected, arch = (
        await inspect(
            stack,
            "image",
            "inspect",
            "--format",
            "{{.Id}} {{.Os}}/{{.Architecture}}",
            f"{stack.name}-file-delivery-go:local",
        )
    ).split()
    if image != expected:
        raise RuntimeError("Unexpected File Delivery image in benchmark")
    return {
        "implementation": impl,
        "image_id": image,
        "platform": arch,
        "source_sha256": stack.delivery_source,
    }


async def finish(process):
    process.stdin.close()
    try:
        async with asyncio.timeout(10):
            await process.wait()
    except TimeoutError:
        process.kill()
        await process.wait()


def stack_pss(samples, postgres=(), *, access_roles=()):
    """Aggregate simultaneous per-container KiB readings, never separate peaks."""

    def summary(values):
        complete = [v for v in values if v is not None]
        return {
            "start_mib": None if values[0] is None else round(values[0] / 1024, 2),
            "end_mib": None if values[-1] is None else round(values[-1] / 1024, 2),
            "peak_mib": round(max(values) / 1024, 2) if len(complete) == len(values) else None,
            "samples": len(values),
            "missing": len(values) - len(complete),
        }

    roles = samples[0].keys()

    totals = [
        sum(row.values()) if row.keys() == roles and None not in row.values() else None
        for row in samples
    ]
    data = {
        "stack": summary(totals),
        "services": {role: summary([row.get(role) for row in samples]) for role in roles},
    }
    if postgres:
        values = [[row.get(role) for role in postgres] for row in samples]
        data["postgres"] = summary([None if None in row else sum(row) for row in values])
    if access_roles:
        values = [[row.get(role) for role in access_roles] for row in samples]
        data["access_group"] = summary([None if None in row else sum(row) for row in values])
    if "identity" in roles:
        group = roles & {"identity", "profile", "session"}
        values = [[row.get(role) for role in group] for row in samples]
        data["profile_group"] = summary([None if None in row else sum(row) for row in values])
    return data


def postgres_usage(window):
    """Keep synchronous PSS, per-instance CPU and peak client counts together."""
    pss = window["memory"]["stack_pss"]
    limits = window["postgres_limits"]

    def cpu(point, scale=1):
        usage = point["cpu"]
        seconds = usage["seconds"]
        if not limits or not limits.keys() <= seconds.keys() & pss["services"].keys():
            raise ValueError("Missing PostgreSQL resource counter")
        return {
            "stack": round(usage["stack_seconds"] * scale, 6),
            "postgres": round(sum(seconds[name] for name in limits) * scale, 6),
            "services": {name: round(value * scale, 6) for name, value in seconds.items()},
        }

    report = {"pss": pss, "cpu_s": cpu(window), "limits": limits}
    if "until_drained" in window:
        drained = window["until_drained"]
        report["cpu_drained_s"] = cpu(drained)
        if count := window.get("profile_reads") or window.get("send_audit", {}).get("confirmed"):
            report["cpu_per_1000"] = cpu(window, 1000 / count)
            report["cpu_drained_per_1000"] = cpu(drained, 1000 / count)
    return report


@asynccontextmanager
async def observers(stack, *, memory_roles=("chat", READER), exclude=(), memory_script=MEMORY):
    rows = await stack.compose("ps", "--status", "running", "--format", "{{.Service}} {{.ID}}")
    containers = dict(line.split() for line in rows.splitlines())
    if len(containers) != len(rows.splitlines()) or not set(memory_roles) <= containers.keys():
        raise RuntimeError("Expected one running container per service")
    for role in exclude:
        containers.pop(role, None)
    # Keep the pipes open across all three phases. A restart breaks the pipe
    # instead of comparing CPU counters from two different server processes.
    async with AsyncExitStack() as cleanup:

        async def watch(*args):
            process = await docker(stack, *args, stdin=asyncio.subprocess.PIPE)
            cleanup.push_async_callback(finish, process)
            return process

        topology = getattr(stack, "storage_topology", None)
        diagnostic = (
            stack.storage_diagnostics if topology else getattr(stack, "session_diagnostics", False)
        )
        if topology and not stack.pg_owners.keys() <= containers.keys():
            raise RuntimeError("Missing PostgreSQL container")
        cpu = {}
        for role, cid in containers.items():
            if diagnostic or topology:
                user = await inspect(stack, "exec", cid, "sh", "-ec", SERVICE_IDS)
                uid, _, gid = user.partition(":")
                if not uid.isdecimal() or not gid.isdecimal():
                    raise RuntimeError(f"Unknown service UID or GID for {role}")
                cpu[role] = await watch(
                    "exec", "-i", "--user", user, cid, "sh", "-ec", STACK_PSS + CPU
                )
            else:
                cpu[role] = await watch("exec", "-i", cid, "sh", "-ec", CPU)
        memory = {
            role: await watch(
                "run",
                "--rm",
                "-i",
                "--network=none",
                "--read-only",
                "--cap-drop=ALL",
                "--pid=container:" + containers[role],
                "--pull=never",
                stack.name + "-backend:local",
                "python",
                "-u",
                "-c",
                memory_script,
            )
            # Topology windows use the synchronized readings of the existing
            # shells only. No extra containers or 50 ms RSS polling on the Pi.
            for role in (() if topology else memory_roles)
        }
        async with asyncio.timeout(60):
            for role, process in (*cpu.items(), *memory.items()):
                if (await process.stdout.readline()).strip() != b"ready":
                    raise RuntimeError(f"Cannot monitor {role}")

        readings = []

        async def snapshot(*, cpu_only=False):
            samples = {} if cpu_only else memory
            # Include the per-second Timeline samples between the two memory
            # boundaries. Leave the post-window drain observation CPU-only.
            # Profile uses these same synchronized shell reads every ten
            # seconds even with expensive request diagnostics disabled.
            periodic = diagnostic or (topology and getattr(stack, "profile_owner", None))
            with_pss = (periodic and bool(readings)) or (not cpu_only and (diagnostic or topology))
            for process in cpu.values():
                process.stdin.write(b"pss\n" if with_pss else b"sample\n")
            for role, process in samples.items():
                process.stdin.write(b"pair\n" if role in ("identity", "session") else b"sample\n")
            async with asyncio.timeout(15):
                counters = {role: int(await p.stdout.readline()) for role, p in cpu.items()}
                usage = {role: json.loads(await p.stdout.readline()) for role, p in samples.items()}
                if with_pss:
                    row = {}
                    for role, process in cpu.items():
                        value = int(await process.stdout.readline())
                        row[role] = value if value >= 0 else None
                    readings.append(row)
                    if not cpu_only and len(readings) > 1:
                        pss = usage["stack_pss"] = stack_pss(
                            readings,
                            stack.pg_owners if topology else (),
                            access_roles=memory_roles
                            if getattr(stack, "access_probe", False)
                            else (),
                        )
                        if topology:
                            pss["periodic"] = len(readings) > 2
                            for role in memory_roles:
                                service = pss["services"][role]
                                usage[role] = {
                                    "pss_start_mib": service["start_mib"],
                                    "pss_end_mib": service["end_mib"],
                                    "pss_peak_mib": service["peak_mib"],
                                    "pss_by_second": {
                                        i: None if r[role] is None else round(r[role] / 1024, 2)
                                        for i, r in enumerate(readings[1:-1], 1)
                                    }
                                    if role in ("identity", "session")
                                    else {},
                                }
                        readings.clear()
                return counters, usage

        yield snapshot


def cpu_metrics(before, after, downloaded_mib):
    if before.keys() != after.keys() or any(after[k] < before[k] for k in before):
        raise RuntimeError("CPU counters changed or reset")
    seconds = {role: (after[role] - start) / 1_000_000 for role, start in before.items()}
    return {
        "seconds": seconds,
        "stack_seconds": round(sum(seconds.values()), 6),
        "seconds_per_gib": {
            name: round(value * 1024 / downloaded_mib, 4) if downloaded_mib else None
            for name, value in (
                (READER, seconds[READER]),
                ("stack", sum(seconds.values())),
            )
        },
    }


def chat_usage(window):
    """Combine all Chat cgroups at the same boundaries, including all Uvicorn children."""
    cpu = window["cpu"]["seconds"]
    roles = [role for role in ("chat", "chat-read", "chat-write") if role in cpu]
    if "chat" not in roles:
        raise ValueError("Missing Chat CPU counter")
    memory = window["memory"]
    usage = {"cpu_seconds": round(sum(cpu[role] for role in roles), 6)}
    for key in ("pss_start_mib", "pss_end_mib"):
        values = [memory[role][key] for role in roles]
        usage[key] = None if None in values else round(sum(values), 2)
    if "until_drained" in window:
        total = window["until_drained"]["cpu"]
        drained = sum(total["seconds"][role] for role in roles)
        usage["cpu_until_drained_seconds"] = round(drained, 6)
        count = 0 if "profile_reads" in window else window["send_audit"].get("confirmed", 0)
        if count:
            usage["cpu_seconds_per_1000_confirmed"] = {
                "chat_total": round(1000 * drained / count, 3),
                "stack": round(1000 * total["stack_seconds"] / count, 3),
            }
    return usage


def identity_usage(window):
    """Keep the original Identity in the cost of the new service."""
    cpu = window["cpu"]["seconds"]
    roles = ["identity"] + (["session"] if "session" in cpu else [])
    memory = [window["memory"][role] for role in roles]
    usage = {"cpu_seconds": round(sum(cpu[role] for role in roles), 6)}

    def total(values):
        return None if None in values else round(sum(values), 2)

    for key in ("pss_start_mib", "pss_end_mib"):
        usage[key] = total([m[key] for m in memory])
    samples = [m.pop("pss_by_second") for m in memory]
    times = set().union(*samples)
    combined = [usage["pss_start_mib"], usage["pss_end_mib"]]
    combined.extend(total([s.get(t) for s in samples]) for t in times)
    usage["pss_missing"] = combined.count(None)
    usage["pss_samples"] = len(combined)
    usage["pss_peak_mib"] = None if None in combined else max(combined)
    if "until_drained" in window:
        drained = window["until_drained"]["cpu"]
        consumed = sum(drained["seconds"][role] for role in roles)
        usage["cpu_until_drained_seconds"] = round(consumed, 6)
        if "profile_reads" not in window and (count := window["send_audit"].get("confirmed", 0)):
            usage["cpu_seconds_per_1000_confirmed"] = {
                "identity_total": round(1000 * consumed / count, 3),
                "stack": round(1000 * drained["stack_seconds"] / count, 3),
            }
    return usage


def swap_pages():
    try:
        return {
            key: int(value)
            for key, value in (
                line.split() for line in Path("/proc/vmstat").read_text().splitlines()
            )
            if key in {"pswpin", "pswpout"}
        }
    except (OSError, ValueError):
        return {}


@asynccontextmanager
async def host_window():
    # These are host observations. Docker Desktop runs containers inside a VM.
    metrics = {}
    samples = [host_memory()]
    start = swap_pages()
    loop = asyncio.get_running_loop()

    def sample():
        nonlocal timer
        samples.append(host_memory())
        timer = loop.call_later(1, sample)

    timer = loop.call_later(1, sample)
    try:
        yield metrics
    finally:
        timer.cancel()
        samples.append(host_memory())
        end = swap_pages()
        metrics["mem_available_min_bytes"] = min(
            (s["MemAvailable"] for s in samples if "MemAvailable" in s), default=None
        )
        metrics["temperature_max_mC"] = max(
            (s["temperature_mC"] for s in samples if "temperature_mC" in s), default=None
        )
        for key in ("pswpin", "pswpout"):
            metrics[key + "_pages"] = delta(start.get(key), end.get(key))


async def idle_phase(snapshot, seconds):
    before, _ = await snapshot()
    begin = clock()
    async with host_window() as metrics:
        await asyncio.sleep(seconds)
    duration = clock() - begin
    after, rss = await snapshot()
    return {
        "seconds": round(duration, 3),
        "host_metrics": metrics,
        "cpu": cpu_metrics(before, after, 0),
        "rss": rss,
    }

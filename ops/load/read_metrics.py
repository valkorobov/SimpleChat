"""Measure File Delivery and Chat without adding Python to the Go image."""

import asyncio
import json
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from time import perf_counter as clock

from idle import delta, host_memory

READER = "file-delivery"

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
done
"""

# The observer joins just the service's PID namespace, with no network or
# application credentials. Its CPU and memory are charged to a separate cgroup.
# With multiple Uvicorn workers PID 1 is their supervisor. Include its children.
MEMORY = """
import json, select, sys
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
while sys.stdin.readline():
    servers = processes()
    samples = [pss()]
    start = peak = mib("status", "VmRSS")
    n = 1
    print("null", flush=True)
    while not select.select([sys.stdin], [], [], 0.05)[0]:
        peak = max(peak, mib("status", "VmRSS"))
        n += 1
        if n % 20 == 0:
            samples.append(pss())
    if not sys.stdin.readline():
        break
    peak = max(peak, mib("status", "VmRSS"))
    if servers != processes():
        raise RuntimeError("Service processes changed during sampling")
    samples.append(pss())
    print(json.dumps({"start_mib": start, "peak_mib": peak, "samples": n + 1,
                      "pss_start_mib": samples[0], "pss_end_mib": samples[-1],
                      "pss_peak_mib": None if None in samples else max(samples),
                      "pss_samples": len(samples)}), flush=True)
"""


async def docker(stack, *args, **kwargs):
    return await asyncio.create_subprocess_exec(
        "docker", *args, env=stack.env, stdout=asyncio.subprocess.PIPE, **kwargs
    )


async def inspect(stack, *args):
    process = await docker(stack, *args)
    result, _ = await process.communicate()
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


@asynccontextmanager
async def observers(stack, *, memory_roles=("chat", READER), exclude=()):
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

        cpu = {
            role: await watch("exec", "-i", cid, "sh", "-ec", CPU)
            for role, cid in containers.items()
        }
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
                MEMORY,
            )
            for role in memory_roles
        }
        async with asyncio.timeout(60):
            for role, process in (*cpu.items(), *memory.items()):
                if (await process.stdout.readline()).strip() != b"ready":
                    raise RuntimeError(f"Cannot monitor {role}")

        async def snapshot(*, cpu_only=False):
            samples = {} if cpu_only else memory
            for process in (*cpu.values(), *samples.values()):
                process.stdin.write(b"sample\n")
            async with asyncio.timeout(15):
                return (
                    {role: int(await p.stdout.readline()) for role, p in cpu.items()},
                    {role: json.loads(await p.stdout.readline()) for role, p in samples.items()},
                )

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
        count = window["send_audit"].get("confirmed", 0)
        if count:
            usage["cpu_seconds_per_1000_confirmed"] = {
                "chat_total": round(1000 * drained / count, 3),
                "stack": round(1000 * total["stack_seconds"] / count, 3),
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

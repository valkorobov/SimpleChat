"""Measure a disposable Media worker including its short-lived decoder processes."""

import asyncio
import platform
import re
from contextlib import asynccontextmanager
from statistics import median
from time import perf_counter, process_time

from media_workload import timings
from read_metrics import inspect, observers
from reads import require
from storage_guard import verify_project

# A separate container shares only the worker's PID namespace. A Go child
# can be forked by any thread. Re-discover all descendants on every sample.
MEMORY = """
import json, select, sys, time
from pathlib import Path
root = Path('/proc/1/root')
cgroup = root / 'sys/fs/cgroup'
if '1' not in (cgroup/'cgroup.procs').read_text().split():
    raise RuntimeError('Expected the Media cgroup')

if (cgroup/'memory.swap.max').read_text().strip() != '0':
    raise RuntimeError('Expected swap disabled in the benchmark container')

def stat(path, name):
    return int(next(line.split()[1] for line in path.read_text().splitlines()
                    if line.startswith(name + ':')))

def swap():
    return {key:int(n) for key,n in (s.split() for s in Path('/proc/vmstat').read_text().splitlines())
            if key in ('pswpin', 'pswpout')}

def sample(pss):
    rss = shared = 0
    for pid in (cgroup/'cgroup.procs').read_text().split():
        if pid == '0':
            continue
        p = Path('/proc')/pid
        status = p/'status'
        if pid != '1' and stat(status, 'PPid') == 0:
            continue
        rss += stat(status, 'VmRSS')
        if pss:
            shared += stat(p/'smaps_rollup','Pss')
    if not rss or (pss and not shared):
        raise RuntimeError('Missing Media samples')
    return rss, shared

print('ready', flush=True)
while sys.stdin.readline():
    start = time.monotonic()
    next_pss = start
    initial = swap()
    pressure = int(Path('/proc/pressure/memory').read_text().split('total=')[1].split()[0])
    samples = missed = peak = mem = temp = 0
    readings = []
    print('null',flush=True)
    while True:
        now = time.monotonic()
        mem = max(mem, int((cgroup/'memory.current').read_text()))
        try:
            rss, pss = sample(now >= next_pss)
            samples += 1
            peak = max(peak,rss)
            if pss:
                readings.append(round(pss/1024,3))
                next_pss += 1
            files = (p for p in (root/'tmp').glob('media-*/*') if p.is_file())
            temp = max(temp, sum(p.stat().st_size for p in files))
        except (FileNotFoundError, ProcessLookupError, StopIteration):
            missed += 1
        if select.select([sys.stdin],[],[],0.05)[0]:
            break
    if not sys.stdin.readline():
        break
    print(json.dumps(dict(samples=samples, missed=missed, pss=readings,
        peak_rss_mib=round(peak/1024,3), peak_cgroup_mib=round(mem/2**20,3),
        peak_tmp_mib=round(temp/2**20,3),
        vm_stall_us=int(Path('/proc/pressure/memory').read_text().split('total=')[1].split()[0])-pressure,
        swap_pages={k:v-initial[k] for k,v in swap().items()})),flush=True)
"""

# Only on the disposable media_db. Timestamps from a single PostgreSQL clock
# allow us to split queue wait, lease duration and outbox acknowledgement
# without transmitting any command data, filenames or user IDs.
STAGES = """
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
CREATE UNLOGGED TABLE pilot_media_stages (
    asset uuid, stage text, at_time timestamptz DEFAULT clock_timestamp()
);
GRANT INSERT ON pilot_media_stages TO sc_media;
CREATE FUNCTION pilot_media_sample() RETURNS trigger LANGUAGE plpgsql
SET search_path = pg_catalog, public AS $$
BEGIN
    IF TG_OP='DELETE' THEN
        INSERT INTO public.pilot_media_stages VALUES (OLD.key,'sent');
    ELSE
        INSERT INTO public.pilot_media_stages VALUES (NEW.id,
            CASE WHEN NEW.lease IS NOT NULL THEN 'claimed'
                 WHEN NEW.available_at IS NULL THEN 'done'
                 ELSE 'queued' END);
    END IF;
    RETURN NULL;
END $$;
CREATE TRIGGER pilot_media_jobs AFTER INSERT OR UPDATE ON media_jobs
    FOR EACH ROW EXECUTE FUNCTION pilot_media_sample();
CREATE TRIGGER pilot_media_publish AFTER DELETE ON service_outbox
    FOR EACH ROW EXECUTE FUNCTION pilot_media_sample();
"""


async def details(db, stack, offset):
    stages = await db.fetch("SELECT asset,stage,at_time FROM pilot_media_stages ORDER BY at_time")
    clocks = {}
    waits, work, publish = [], [], []
    pending = peak = retries = 0
    for asset, stage, now in stages:
        points = clocks.setdefault(asset, {})
        if stage == "queued":
            if "claimed" in points:
                retries += 1
            pending += 1
            peak = max(peak, pending)
        if stage == "claimed" and "queued" in points:
            waits.append((now - points["queued"]).total_seconds())
            pending -= 1
        if stage == "done" and "claimed" in points:
            work.append((now - points["claimed"]).total_seconds())
        if stage == "sent" and "done" in points:
            publish.append((now - points["done"]).total_seconds())
        points[stage] = now
    ticks = (await trace_times(stack))[offset:]
    scans = [n for name, n in ticks if name == "scan"]
    transforms = [n for name, n in ticks if name == "process"]
    require(len(scans) == len(transforms), "Incomplete scan timing")
    return dict(
        queue_ms=timings(waits),
        job_ms=timings(work),
        publish_ms=timings(publish),
        queue_peak=peak,
        retries=retries,
        scan_ms=timings(scans),
        transform_ms=timings(total - scan for total, scan in zip(transforms, scans, strict=True)),
    )


async def trace_times(stack):
    logs = await stack.compose("logs", "--no-color", "--no-log-prefix", "media")
    return [
        (kind, int(ns) / 1e9) for kind, ns in re.findall(r"media_timing (scan|process) (\d+)", logs)
    ]


async def background(stack):
    """Observe pressure, cgroups and power mode outside the measured interval."""
    ids = (await stack.compose("ps", "--status", "running", "-q")).split()
    info = await inspect(
        stack,
        "inspect",
        "--format",
        "{{.HostConfig.Memory}} {{.HostConfig.MemorySwap}} {{.RestartCount}} {{.State.OOMKilled}}",
        *ids,
    )
    require(
        len(ids) == len(stack.storage_meta["images"])
        and set(info.splitlines()) == {"2147483648 2147483648 0 false"},
        "Missing container, memory limit change, OOM or restart",
    )
    # Mac hosts can keep unrelated projects running. Never pause or
    # reconfigure them. Capture host load and pressure, without container names.
    host = {}
    if platform.system() == "Darwin":
        process = await asyncio.create_subprocess_exec(
            "sysctl", "-n", "kern.memorystatus_vm_pressure_level", stdout=asyncio.subprocess.PIPE
        )
        value, _ = await process.communicate()
        require(process.returncode == 0 and value.strip().isdigit(), "Missing Mac memory pressure")
        host["pressure"] = int(value)
        require(host["pressure"] == 1, "Elevated Mac memory pressure")
    vm = await stack.compose(
        "exec",
        "-T",
        "media",
        "sh",
        "-ec",
        "grep '^pswp' /proc/vmstat; sleep 1; grep '^pswp' /proc/vmstat; "
        "cat /proc/loadavg /proc/pressure/memory /sys/fs/cgroup/memory.swap.current",
    )
    initial_in, initial_out, final_in, final_out, load, pressure, _, swap = vm.splitlines()
    host["vm_swap_pages_1s"] = {
        "in": int(final_in.split()[1]) - int(initial_in.split()[1]),
        "out": int(final_out.split()[1]) - int(initial_out.split()[1]),
    }
    require(swap == "0", "Media swapped")
    if load:
        host["tasks"] = int(load.split()[3].partition("/")[0])
    host.update(
        load_1m=float(load.split()[0]), memory_psi_10s_pct=float(pressure.split()[1].split("=")[1])
    )
    require(host["memory_psi_10s_pct"] < 1, "High VM memory pressure before measurement")
    require(host["load_1m"] < stack.storage_meta["cpu_count"], "High background load")
    return host


@asynccontextmanager
async def observe(stack):
    verify_project(stack)
    require(
        stack.media_pilot and not stack.reference_state,
        "Expected an isolated Media project",
    )
    db = stack.databases["media"]
    await db.execute(STAGES)
    async with observers(stack, memory_roles=("media",), memory_script=MEMORY) as snapshot:
        yield Observer(stack, db, snapshot)


class Observer:
    def __init__(self, stack, db, snapshot):
        self.stack, self.db, self.snapshot = stack, db, snapshot

    async def transactions(self):
        return await self.db.fetchval(
            "SELECT xact_commit+xact_rollback FROM pg_stat_database WHERE datname=current_database()"
        )

    async def claims(self):
        # Both implementations issue one SKIP LOCKED query per queue wake.
        # Only count calls in the isolated database. Never export SQL text.
        return await self.db.fetchval("""
            SELECT COALESCE(sum(calls), 0)::bigint FROM pg_stat_statements
            WHERE dbid = (SELECT oid FROM pg_database WHERE datname=current_database())
              AND userid = 'sc_media'::regrole
              AND query ILIKE '%media_jobs%' AND query ILIKE '%skip locked%'
        """)

    @asynccontextmanager
    async def window(self, name):
        preflight = await background(self.stack)
        await self.db.execute("TRUNCATE pilot_media_stages")
        offset = len(await trace_times(self.stack))
        if name == "idle":
            initial_claims = await self.claims()
        tx = await self.transactions()
        metrics = {"preflight": preflight}
        before, _ = await self.snapshot()
        start, cpu = perf_counter(), process_time()
        fixed = None

        async def sample():
            await asyncio.sleep(60)
            return (await self.snapshot(cpu_only=True))[0]

        if name in ("text", "mixed"):
            fixed = asyncio.create_task(sample())
        try:
            yield metrics
        finally:
            if fixed and perf_counter() - start < 60 and not fixed.done():
                fixed.cancel()
            if fixed:
                await asyncio.gather(fixed, return_exceptions=True)
        seconds = perf_counter() - start
        generator = process_time() - cpu
        after, usage = await self.snapshot()
        memory = usage["media"]
        pss = memory.pop("pss")
        require(pss and memory["samples"] > 0, "Missing PSS or RSS")
        # VM-wide counters include unrelated Docker Desktop projects. Keep
        # them as a diagnostic alongside pressure and the no-swap cgroup check.
        if any(memory["swap_pages"].values()):
            print("VM swap pages", memory["swap_pages"], flush=True)
        memory["pss_mib"] = round(median(pss), 3)
        memory["pss_peak_mib"] = max(pss)
        memory["pss_samples"] = len(pss)

        def delta(reading):
            require(
                before.keys() == reading.keys() and all(reading[k] >= v for k, v in before.items()),
                "CPU counter reset",
            )
            return {k: round((reading[k] - v) / 1e6, 6) for k, v in before.items()}

        metrics.update(
            cpu_s=delta(after),
            memory=memory,
            seconds=round(seconds, 6),
            generator_cpu_s=round(generator, 6),
            transactions=await self.transactions() - tx,
        )
        if fixed and not fixed.cancelled():
            metrics["cpu_60_s"] = delta(fixed.result())
        if name == "idle":
            metrics["empty_queue_checks"] = await self.claims() - initial_claims
            require(metrics["empty_queue_checks"] > 0, "Missing idle Media queue samples")
        metrics.update(await details(self.db, self.stack, offset))
        if name in ("single", "parallel", "large", "burst", "mixed"):
            require(metrics["scan_ms"].get("n", 0) > 0, "Missing scan measurements")

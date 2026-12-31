"""Read-only PostgreSQL 18 and Linux samples for the disposable load fixture."""

import asyncio
import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path

import asyncpg
from read_metrics import docker, inspect
from window_metrics import pressure


def monotonic_us():
    return time.monotonic_ns() // 1000


# Do not query SQL text, arguments, client addresses, relation names or application names.
# One process can appear in many samples. For an idle blocker include its backend_start
# too, so that a later process with the same PID cannot be mistaken for this blocker.
ACTIVITY = """
WITH processes AS MATERIALIZED (
    SELECT pid, (extract(epoch from backend_start)*1000000)::bigint AS backend_start_us,
           usename AS role, backend_type, state,
           coalesce(wait_event_type || '.' || wait_event, 'running') AS wait,
           CASE WHEN wait_event_type = 'Lock' THEN pg_blocking_pids(pid)
                ELSE '{}'::int[] END AS blockers,
           CASE WHEN wait_event_type = 'Lock' THEN
               ARRAY(SELECT DISTINCT l.locktype FROM pg_locks l
                     WHERE NOT l.granted AND l.pid = p.pid)
                ELSE '{}'::text[] END AS locks
    FROM pg_stat_activity p
    WHERE pid <> pg_backend_pid()
)
SELECT * FROM processes
WHERE state IS DISTINCT FROM 'idle' AND wait NOT LIKE 'Activity.%'
   OR pid IN (SELECT unnest(blockers) FROM processes)
"""

# pg_stat_io in PostgreSQL 18 reports normal WAL operations and initialization
# of WAL segments separately. Keep NULL for unavailable counters.
COUNTERS = """
WITH io AS (
    SELECT CASE WHEN object = 'wal' AND context = 'init' THEN 'wal_init'
                WHEN object = 'wal' THEN 'wal'
                WHEN object = 'temp relation' THEN 'temp'
                WHEN context = 'vacuum' THEN 'vacuum' ELSE 'relation' END AS kind,
           sum(reads) AS reads, sum(read_bytes) AS read_bytes, sum(read_time) AS read_time,
           sum(writes) AS writes, sum(write_bytes) AS write_bytes, sum(write_time) AS write_time,
           sum(fsyncs) AS fsyncs, sum(fsync_time) AS fsync_time,
           max(stats_reset) AS stats_reset
    FROM pg_stat_io GROUP BY 1
), db AS (
    SELECT datname, xact_commit, xact_rollback, blks_read, blks_hit, blk_read_time,
           blk_write_time, temp_bytes, deadlocks, stats_reset
    FROM pg_stat_database
    WHERE datname IN ('identity_db', 'chat_db', 'media_db', 'notifications_db',
                      'profile_db', 'inbox_db', 'realtime_db')
)
SELECT json_build_object(
    'insert_lsn', pg_wal_lsn_diff(pg_current_wal_insert_lsn(), '0/0'),
    'write_lsn', pg_wal_lsn_diff(pg_current_wal_lsn(), '0/0'),
    'flush_lsn', pg_wal_lsn_diff(pg_current_wal_flush_lsn(), '0/0'),
    'wal', (SELECT row_to_json(w) FROM pg_stat_wal w),
    'checkpointer', (SELECT row_to_json(c) FROM pg_stat_checkpointer c),
    'bgwriter', (SELECT row_to_json(b) FROM pg_stat_bgwriter b),
    'io', (SELECT json_object_agg(kind, to_jsonb(io)-'kind') FROM io),
    'database', (SELECT json_object_agg(datname, to_jsonb(db)-'datname') FROM db)
)
"""

SETTINGS = """
SELECT name, current_setting(name) AS value FROM pg_settings
WHERE name IN ('server_version_num','fsync','synchronous_commit','full_page_writes',
    'wal_sync_method','wal_level','wal_buffers','wal_segment_size','wal_compression',
    'wal_init_zero','wal_recycle','wal_writer_delay','wal_writer_flush_after',
    'min_wal_size','max_wal_size','checkpoint_timeout','checkpoint_completion_target',
    'checkpoint_flush_after','shared_buffers','work_mem','autovacuum','autovacuum_naptime',
    'track_counts','track_io_timing','track_wal_io_timing','log_checkpoints')
"""

# Never sum a partition with the device that owns it. Linux sectors here are 512 bytes.
DEVICE = re.compile(r"(?:mmcblk[0-9]+|[sv]d[a-z]+|nvme[0-9]+n[0-9]+)")
DISK_FIELDS = (
    "reads",
    "reads_merged",
    "sectors_read",
    "read_ms",
    "writes",
    "writes_merged",
    "sectors_written",
    "write_ms",
    "in_flight",
    "io_ms",
    "weighted_ms",
    "discards",
    "discards_merged",
    "sectors_discarded",
    "discard_ms",
    "flushes",
    "flush_ms",
)


def diskstats(path=Path("/proc/diskstats")):
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return {}
    rows = {}
    for line in lines:
        major, minor, name, *numbers = line.split()
        if DEVICE.fullmatch(name) and len(numbers) >= 11:
            values = dict(zip(DISK_FIELDS, map(int, numbers), strict=False))
            rows[name] = {"dev": f"{major}:{minor}", **values}
    return rows


def fields(path, wanted):
    try:
        return {
            k.rstrip(":"): int(value)
            for k, value, *_ in (line.split() for line in path.read_text().splitlines())
            if k.rstrip(":") in wanted
        }
    except OSError:
        return {}


def host(proc=Path("/proc")):
    data = fields(proc / "stat", {"procs_running", "procs_blocked"})
    data.update(fields(proc / "vmstat", {"pswpin", "pswpout"}))
    for k, v in fields(proc / "meminfo", {"Dirty", "Writeback", "MemAvailable"}).items():
        data[k] = v * 1024
    try:
        numbers = (proc / "stat").read_text().splitlines()[0].split()[1:9]
        keys = "user nice system idle iowait irq softirq steal".split()
        data["cpu"] = dict(zip(keys, map(int, numbers), strict=True))
    except OSError:
        pass
    data["pressure_us"] = pressure()
    return data


def cgroup(path):
    if path is None:
        return {"cpu_us": None, "io": None}
    usage = fields(path / "cpu.stat", {"usage_usec", "throttled_usec"})
    try:
        io = {}
        for line in (path / "io.stat").read_text().splitlines():
            dev, *values = line.split()
            io[dev] = {
                key: int(value)
                for key, value in (pair.split("=", 1) for pair in values)
                if key in {"rbytes", "wbytes", "rios", "wios", "dbytes", "dios"}
            }
    except OSError:
        io = None
    return {
        "cpu_us": usage.get("usage_usec"),
        "throttled_us": usage.get("throttled_usec"),
        "io": io,
    }


def cgroup_path(pid, cid, proc=Path("/proc"), root=Path("/sys/fs/cgroup")):
    # Docker Desktop's PIDs belong to a separate machine. Only use cgroup v2
    # paths which name this exact container, and skip unreadable counters.
    try:
        rows = (proc / str(pid) / "cgroup").read_text().splitlines()
    except OSError:
        return None
    for line in rows:
        if line.startswith("0::/"):
            relative = Path(line[4:])
            if not relative.is_absolute() and ".." not in relative.parts and cid in relative.name:
                return root / relative
    return None


async def containers(stack):
    ids = (await stack.compose("ps", "--status", "running", "-q")).splitlines()
    if not ids:
        raise RuntimeError("Missing disposable load containers")
    template = (
        '{{index .Config.Labels "com.docker.compose.project"}} '
        '{{index .Config.Labels "com.docker.compose.service"}} {{.Id}} {{.State.Pid}}'
    )
    lines = await inspect(stack, "inspect", "--type", "container", "--format", template, *ids)
    paths = {}
    expected = getattr(stack, "pg_owners", {"db": ()})
    databases = {}
    for row in lines.splitlines():
        project, role, cid, pid = row.split()
        if project != stack.name or role in paths or not re.fullmatch("[0-9a-f]{64}", cid):
            raise RuntimeError("Unexpected load project or replica")
        paths[role] = cgroup_path(int(pid), cid)
        if role in expected:
            databases[role] = cid
    if databases.keys() != expected.keys():
        raise RuntimeError("Missing disposable database container")
    return databases, paths


# The database's messages may include credentials or application content.
# Retain only the fixed event and the Docker timestamp, never a log line.
CHECKPOINT = re.compile(
    rb"^(\d{4}-\d\d-\d\dT[0-9:.]+Z) [^\n]*?LOG:\s+checkpoint (starting|complete):"
)


def checkpoint_events(raw, offset_us, start_us, end_us):
    events = []
    for line in raw.splitlines():
        match = CHECKPOINT.match(line)
        if match:
            wall = datetime.fromisoformat(match[1].decode())
            at = round(wall.timestamp() * 1_000_000) - offset_us
            if start_us <= at <= end_us:
                events.append({"at_us": at, "event": match[2].decode()})
    return events


async def checkpoints(stack, cid, offset_us, start_us, end_us):
    since = datetime.fromtimestamp((start_us + offset_us) / 1e6, UTC).isoformat()
    proc = await docker(
        stack, "logs", "--timestamps", "--since", since, cid, stderr=asyncio.subprocess.STDOUT
    )
    raw, _ = await proc.communicate()
    if proc.returncode:
        return None
    return checkpoint_events(raw, offset_us, start_us, end_us)


def check_reset(previous, current):
    for name in ("insert_lsn", "write_lsn", "flush_lsn"):
        if current[name] < previous[name]:
            raise RuntimeError("PostgreSQL WAL position decreased")
    for section in ("wal", "checkpointer", "bgwriter", "io", "database"):
        before, after = previous[section], current[section]
        pairs = [(before, after)]
        if section in ("io", "database"):
            if before.keys() != after.keys():
                raise RuntimeError("Missing PostgreSQL statistics")
            pairs = [(row, after[key]) for key, row in before.items()]
        for old, new in pairs:
            if old["stats_reset"] != new["stats_reset"]:
                raise RuntimeError("PostgreSQL statistics reset")


async def settings(db):
    result = dict(await db.fetch(SETTINGS))
    result["segment_bytes"] = await db.fetchval(
        "SELECT pg_size_bytes(current_setting('wal_segment_size'))"
    )
    if not 180000 <= int(result["server_version_num"]) < 190000:
        raise RuntimeError("PostgreSQL 18 expected")
    if any(result[key] != "on" for key in ("fsync", "synchronous_commit", "full_page_writes")):
        raise RuntimeError("Expected synchronous durable writes")
    return result


async def counters(db, segment_bytes):
    row = json.loads(await db.fetchval(COUNTERS))
    row["segment"], row["segment_offset"] = divmod(row["insert_lsn"], segment_bytes)
    return row


class Probe:
    """Collect data on the Pi's monotonic clock. Control windows have only boundary samples."""

    def __init__(self, stack, result, detailed, interval_ms=100):
        if interval_ms not in (100, 200):
            raise ValueError("Expected a 100 or 200 ms period")
        self.stack = stack
        self.result = result
        self.detailed = detailed
        self.interval_us = 1000 * interval_ms
        self.phases = {}
        self.samples = []
        self.paths = {}
        self.lock = asyncio.Lock()
        self.stop = asyncio.Event()
        self.previous = {}
        self.missed = 0
        self.cpu_ns = 0
        self.task = None
        self.databases = {}
        self.configs = {}
        self.topology = getattr(stack, "storage_topology", None)
        self.owners = getattr(stack, "pg_owners", {"db": ()})
        self.chat = next((name for name, owners in self.owners.items() if "chat" in owners), "db")

    def mark(self, name):
        self.phases[name] = monotonic_us()

    async def snapshot(self, name):
        self.mark(name)
        return await self._sample(full=True, phase=name)

    async def _postgres(self, name, conn, full):
        sample = {"start_us": monotonic_us()}
        if self.detailed:
            sample["activity_start_us"] = monotonic_us()
            rows = await conn.fetch(ACTIVITY)
            sample["activity_end_us"] = monotonic_us()
            start = time.thread_time_ns()
            sample["activity"] = [dict(row) for row in rows]
            self.cpu_ns += time.thread_time_ns() - start
        if full:
            pg = await counters(conn, self.configs[name]["segment_bytes"])
            if self.topology and (pg["database"] or {}).keys() != {
                owner + "_db" for owner in self.owners[name]
            }:
                raise RuntimeError(f"Unexpected application databases on {name}")
            if name in self.previous:
                check_reset(self.previous[name], pg)
            self.previous[name] = sample["pg"] = pg
        sample["end_us"] = monotonic_us()
        return sample

    async def _sample(self, *, full, phase=None):
        async with self.lock:
            start = time.thread_time_ns()
            sample = {"start_us": monotonic_us(), "disk": diskstats()}
            if phase:
                sample["phase"] = phase
            if full:
                sample["host"] = host()
                sample["cgroups"] = {name: cgroup(path) for name, path in self.paths.items()}
            self.cpu_ns += time.thread_time_ns() - start
            if self.topology:
                # All clusters share one time boundary and one host/disk reading.
                async with asyncio.TaskGroup() as group:
                    tasks = {
                        name: group.create_task(self._postgres(name, conn, full))
                        for name, conn in self.databases.items()
                    }
                sample["instances"] = {name: task.result() for name, task in tasks.items()}
            else:
                pg = await self._postgres("db", self.databases["db"], full)
                sample.update({k: v for k, v in pg.items() if k not in ("start_us", "end_us")})
            sample["end_us"] = monotonic_us()
            self.samples.append(sample)
            return sample

    async def _poll(self):
        deadline = self.phases["probe_start"] + self.interval_us
        full_at = self.phases["probe_start"] + 1_000_000
        while not self.stop.is_set():
            try:
                await asyncio.wait_for(self.stop.wait(), max(0, deadline - monotonic_us()) / 1e6)
                return
            except TimeoutError:
                pass
            current = monotonic_us()
            full = current >= full_at
            await self._sample(full=full)
            if full:
                full_at += 1_000_000
            deadline += self.interval_us
            # A stalled observer must not replay old samples in a burst.
            while deadline <= monotonic_us():
                deadline += self.interval_us
                self.missed += 1

    async def _connect(self, name):
        conn = await asyncpg.connect(
            host="127.0.0.1",
            port=await self.stack.port(name, 5432),
            database="postgres",
            user="simplechat",
            password=self.stack.env["LOAD_DB_PASSWORD"],
            command_timeout=10,
            server_settings={
                "application_name": "storage-observer",
                "default_transaction_read_only": "on",
            },
        )
        self.databases[name] = conn
        self.configs[name] = config = await settings(conn)
        if self.detailed and any(
            config.get(key) != "on"
            for key in ("track_io_timing", "track_wal_io_timing", "log_checkpoints")
        ):
            raise RuntimeError(f"Missing PostgreSQL storage diagnostic settings on {name}")

    async def _close(self):
        await asyncio.gather(*(conn.close(timeout=5) for conn in self.databases.values()))

    async def __aenter__(self):
        if not re.fullmatch(r"sc-load-[0-9a-f]{16}", self.stack.name) or (
            self.stack.env.get("COMPOSE_PROJECT_NAME") != self.stack.name
        ):
            raise RuntimeError("Expected an isolated load project")
        self.cids, self.paths = await containers(self.stack)
        try:
            for name in self.owners:
                await self._connect(name)
            self.offset = time.time_ns() // 1000 - monotonic_us()
            await self.snapshot("probe_start")
            if self.detailed:
                self.task = asyncio.create_task(self._poll())
        except BaseException:
            await self._close()
            raise
        return self

    async def __aexit__(self, exc_type, exc, tb):
        try:
            if exc_type is not None:
                # On a host guard cancellation, do not delay teardown with more probes.
                return False
            await self.snapshot("post_drain")
            if self.detailed:
                # Cumulative PostgreSQL statistics can trail transaction completion.
                await asyncio.sleep(1.1)
            self.stop.set()
            if self.task:
                await self.task
            await self.snapshot("probe_end")
        finally:
            self.stop.set()
            if self.task:
                if not self.task.done():
                    self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
            await self._close()
        offset = time.time_ns() // 1000 - monotonic_us()
        events = dict.fromkeys(self.owners)
        if self.detailed:
            observations = await asyncio.gather(
                *(
                    checkpoints(
                        self.stack,
                        self.cids[name],
                        self.offset,
                        self.phases["probe_start"],
                        self.phases["probe_end"],
                    )
                    for name in self.owners
                )
            )
            events = dict(zip(self.owners, observations, strict=True))
        storage = self.result["storage"] = {
            "settings": self.configs[self.chat],
            "phases": self.phases,
            "samples": self.samples,
            "clock_drift_us": offset - self.offset,
            "checkpoint_events": events[self.chat],
            "cost": {
                "interval_us": self.interval_us if self.detailed else None,
                "missed": self.missed,
                "max_sample_us": max(row["end_us"] - row["start_us"] for row in self.samples),
                "local_sampling_cpu_us": self.cpu_ns // 1000,
            },
        }
        if self.topology:
            storage["chat_instance"] = self.chat
            storage["instances"] = {
                name: {
                    "owners": list(owners),
                    "settings": self.configs[name],
                    "checkpoint_events": events[name],
                }
                for name, owners in self.owners.items()
            }


async def background(seconds=60):
    """Sample ambient activity without creating a stack or contacting Docker."""
    if not 1 <= seconds <= 600:
        raise ValueError("Expected 1–600 seconds")
    begin = monotonic_us()
    rows = []
    for second in range(seconds + 1):
        await asyncio.sleep(max(0, begin + 1_000_000 * second - monotonic_us()) / 1e6)
        row = {"start_us": monotonic_us(), "disk": diskstats(), "host": host()}
        row["end_us"] = monotonic_us()
        rows.append(row)
    return {"phases": {"start": begin, "end": monotonic_us()}, "samples": rows}


if __name__ == "__main__":
    print(json.dumps(asyncio.run(background())))

"""Sample the physical disks used by an isolated load project without polling Docker."""

import asyncio
from collections import Counter
from math import ceil
from time import thread_time_ns

from storage_probe import DEVICE, diskstats, host, monotonic_us

POLICY = {
    "sample_s": 1,
    "max_gap_s": 2,
    "tail_s": 60,
    "warn_write_ms": 50,
    "warn_samples": 3,
    "warn_psi_pct": 10,
    "warn_queue": 1,
    "critical_ms": 150,
    "critical_samples": 2,
    "stall_samples": 2,
    "resume_s": 10,
    "max_pause_s": 60,
    "min_rate_factor": 0.125,
    "settle_s": 30,
    "max_settle_s": 120,
}


class SafetyStop(RuntimeError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def _read(devices):
    disks = diskstats()
    system = host()  # Includes the cumulative PSI counters from window_metrics.pressure().
    if not devices.keys() <= disks.keys():
        raise SafetyStop("io_device_missing")
    if not {"Dirty", "Writeback", "cpu"} <= system.keys() or "iowait" not in system["cpu"]:
        raise SafetyStop("io_host_missing")
    return {
        "at_us": monotonic_us(),
        "disk": {name: disks[name] for name in devices},
        "host": system,
    }


def _delta(a, b):
    if b < a:
        raise SafetyStop("io_counter_reset")
    return b - a


def _disk(a, b, us):
    if a["dev"] != b["dev"]:
        raise SafetyStop("io_device_changed")
    # in_flight is a gauge. All other fields are cumulative. A flush or discard
    # completing without an application read/write is still forward progress.
    if a.keys() != b.keys():
        raise SafetyStop("io_device_missing")
    diff = {k: _delta(a[k], b[k]) for k in a if k not in ("dev", "in_flight")}
    reads, writes = diff["reads"], diff["writes"]
    return {
        "reads": reads,
        "writes": writes,
        "completed": reads + writes + diff.get("flushes", 0) + diff.get("discards", 0),
        "read_ms": round(diff["read_ms"] / reads, 3) if reads else None,
        "write_ms": round(diff["write_ms"] / writes, 3) if writes else None,
        "read_mib_s": round(diff["sectors_read"] * 1e6 / (2048 * us), 3),
        "write_mib_s": round(diff["sectors_written"] * 1e6 / (2048 * us), 3),
        "queue": round(diff["weighted_ms"] * 1000 / us, 3),
        "in_flight": b["in_flight"],
    }


def _interval(start, end):
    us = end["at_us"] - start["at_us"]
    if us <= 0:
        raise SafetyStop("io_clock")
    a, b = start["host"], end["host"]
    if a["cpu"].keys() != b["cpu"].keys():
        raise SafetyStop("io_host_missing")
    ticks = {k: _delta(v, b["cpu"][k]) for k, v in a["cpu"].items()}
    total = sum(ticks.values())
    old, new = (x.get("pressure_us", {}).get("io") for x in (a, b))
    return {
        "end_us": end["at_us"],
        "duration_s": us / 1e6,
        "disk": {name: _disk(v, end["disk"][name], us) for name, v in start["disk"].items()},
        "iowait_pct": round(ticks["iowait"] * 100 / total, 3) if total else None,
        "cpu_busy_pct": round((total - ticks["idle"] - ticks["iowait"]) * 100 / total, 3)
        if total and "idle" in ticks
        else None,
        "psi_io_pct": None if None in (old, new) else round(_delta(old, new) * 100 / us, 3),
        "dirty_bytes": b["Dirty"],
        "writeback_bytes": b["Writeback"],
    }


def _p95(histogram):
    # Nearest rank over intervals containing writes. Empty seconds are not 0 ms.
    remaining = ceil(histogram.total() * 0.95)
    for value, n in sorted(histogram.items()):
        remaining -= n
        if remaining <= 0:
            return value
    return None


class _Summary:
    """Exact boundary deltas and peaks of the periodic samples, with no raw history."""

    def __init__(self, start):
        self.start = start
        self.samples = self.warnings = 0
        self.writes = {name: Counter() for name in start["disk"]}
        self.max_queue = dict.fromkeys(start["disk"], None)
        self.max_dirty = start["host"]["Dirty"]
        self.max_writeback = start["host"]["Writeback"]

    def add(self, row):
        self.samples += 1
        self.warnings += int(bool(row["warnings"]))
        self.max_dirty = max(self.max_dirty, row["dirty_bytes"])
        self.max_writeback = max(self.max_writeback, row["writeback_bytes"])
        for name, d in row["disk"].items():
            self.max_queue[name] = max(self.max_queue[name] or 0, d["queue"])
            if d["write_ms"] is not None:
                self.writes[name][round(d["write_ms"], 1)] += 1

    def result(self, end):
        row = _interval(self.start, end)
        for name, d in row["disk"].items():
            d["max_queue"] = self.max_queue[name]
            d["p95_write_ms"] = _p95(self.writes[name])
        return row | {
            "start_us": self.start["at_us"],
            "samples": self.samples,
            "warnings": self.warnings,
            "dirty_max_bytes": max(self.max_dirty, row["dirty_bytes"]),
            "writeback_max_bytes": max(self.max_writeback, row["writeback_bytes"]),
        }


class _DiskState:
    def __init__(self):
        self.slow = self.critical = self.stalled = 0
        self.queue = None

    def check(self, disk, psi):
        read, write = disk["read_ms"], disk["write_ms"]
        stalled = disk["in_flight"] > 0 and not disk["completed"]
        self.stalled = self.stalled + 1 if stalled else 0
        severe = any(t is not None and t > POLICY["critical_ms"] for t in (read, write))
        self.critical = self.critical + 1 if severe else 0
        self.slow = self.slow + 1 if write is not None and write > POLICY["warn_write_ms"] else 0
        self.growing = (
            self.queue is not None
            and disk["queue"] > self.queue
            and disk["queue"] >= POLICY["warn_queue"]
        )
        self.queue = disk["queue"]
        if self.stalled >= POLICY["stall_samples"]:
            raise SafetyStop("io_stalled")
        if self.critical >= POLICY["critical_samples"]:
            raise SafetyStop("io_latency")
        if self.slow >= POLICY["warn_samples"]:
            return "slow_writes"
        if self.growing and psi is not None and psi >= POLICY["warn_psi_pct"]:
            return "queue_pressure"
        return None


class Observer:
    def __init__(self, devices, report):
        self.name = "preflight"
        self.report = report
        if not devices or any(not isinstance(d, str) or not DEVICE.fullmatch(d) for d in devices):
            raise self._stop("io_device_missing")
        self.devices = {d: _DiskState() for d in devices}
        report.update(
            policy=POLICY.copy(),
            stages=[],
            tail=[],
            missed=0,
            psi_missing=0,
            sample_cpu_us=0,
            pauses=0,
            pause_s=0,
            rate_factor=1.0,
        )
        self.last = self.boundary = None
        self.updated = asyncio.Event()
        self.pause = False
        self.quiet_since = 0

    def _read(self):
        before = thread_time_ns()
        try:
            current = _read(self.devices)
            if self.boundary is not None:
                # Stage boundaries have their own readings between regular ticks.
                # Detect a reset even if a busy counter recovered by the next tick.
                _interval(self.boundary, current)
            return current
        except (OSError, KeyError, IndexError, ValueError) as exc:
            raise SafetyStop("io_sample_invalid") from exc
        finally:
            self.report["sample_cpu_us"] += (thread_time_ns() - before) // 1000

    def _stop(self, reason):
        self.report.setdefault(
            "stop", {"stage": self.name, "reason": reason, "at_us": monotonic_us()}
        )
        return SafetyStop(reason)

    def _close_stage(self, end):
        if end["at_us"] > self.summary.start["at_us"]:
            self.report["stages"].append({"name": self.name, **self.summary.result(end)})

    def stage(self, name):
        if self.name == name or "stop" in self.report:
            return
        if self.last is not None:
            try:
                end = self._read()
                self._close_stage(end)
                self.boundary = end
                self.summary = _Summary(end)
            except SafetyStop as exc:
                raise self._stop(exc.reason) from exc
        self.name = name

    def _sample(self, current):
        now = current["at_us"]
        if self.last is None:
            self.total = _Summary(current)
            self.summary = _Summary(current)
            self.quiet_since = now
            self.last = self.boundary = current
            return
        gap = (now - self.last["at_us"]) / 1e6
        if gap > POLICY["max_gap_s"]:
            self.report["missed"] += int(gap / POLICY["sample_s"]) - 1
            raise SafetyStop("io_sample_gap")
        same_stage = self.last["at_us"] >= self.summary.start["at_us"]
        row = _interval(self.last, current)
        self.last = self.boundary = current
        row.update(stage=self.name, warnings={})
        tail = self.report["tail"]
        tail.append(row)
        while now - tail[0]["end_us"] >= POLICY["tail_s"] * 1e6:
            tail.pop(0)
        if row["psi_io_pct"] is None:
            self.report["psi_missing"] += 1
        try:
            for name, disk in row["disk"].items():
                state = self.devices[name]
                warning = state.check(disk, row["psi_io_pct"])
                if warning:
                    row["warnings"][name] = warning
                    self.pause = True
                if (
                    warning
                    or state.critical
                    or state.stalled
                    or state.growing
                    or (self.pause and state.slow)
                ):
                    self.quiet_since = now
        finally:
            # A second straddling a stage boundary counts toward the whole-run
            # p95 only. The stage totals above use the exact boundary counters.
            if same_stage:
                self.summary.add(row)
            self.total.add(row)
        self.updated.set()

    async def run(self):
        try:
            while True:
                self._sample(self._read())
                try:
                    await asyncio.sleep(POLICY["sample_s"])
                except asyncio.CancelledError:
                    # Preserve the last partial interval (including short cleanup
                    # stages) without feeding a fractional sample to the policy.
                    if "stop" not in self.report:
                        self.boundary = self._read()
                    raise
        except SafetyStop as exc:
            raise self._stop(exc.reason) from exc

    async def _wait(self, start, seconds, limit_s, reason):
        try:
            async with asyncio.timeout(limit_s):
                while (
                    self.last is None
                    or self.last["at_us"] < max(start, self.quiet_since) + seconds * 1e6
                ):
                    self.updated.clear()
                    await self.updated.wait()
        except TimeoutError as exc:
            raise self._stop(reason) from exc

    async def background(self, seconds):
        """One fixed observation window. Never extend it to wait for a better result."""
        while self.last is None or (self.last["at_us"] - self.total.start["at_us"] < seconds * 1e6):
            self.updated.clear()
            await self.updated.wait()
        quiet_us = self.last["at_us"] - self.quiet_since
        self.report["quiet_s"] = quiet_us / 1e6
        self.report["stable"] = quiet_us >= POLICY["settle_s"] * 1e6

    async def settle(self, seconds=POLICY["settle_s"], timeout=POLICY["max_settle_s"]):  # noqa: ASYNC109
        await self._wait(monotonic_us(), seconds, timeout, "io_settle_timeout")
        self.pause = False

    async def before_batch(self):
        if self.pause:
            start = monotonic_us()
            self.report["pauses"] += 1
            try:
                await self._wait(0, POLICY["resume_s"], POLICY["max_pause_s"], "io_pause_timeout")
            finally:
                self.report["pause_s"] += (monotonic_us() - start) / 1e6
            self.pause = False
            self.report["rate_factor"] = max(
                POLICY["min_rate_factor"], self.report["rate_factor"] / 2
            )
        return self.report["rate_factor"]

    def finish(self):
        if self.last is None or "total" in self.report:
            return
        self._close_stage(self.boundary)
        if self.boundary["at_us"] > self.total.start["at_us"]:
            self.report["total"] = self.total.result(self.boundary)

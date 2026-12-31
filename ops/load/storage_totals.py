"""Summarize a storage window without retaining per-request or process identifiers."""

from itertools import pairwise
from math import ceil


def elapsed_ms(at, origin):
    return round((at - origin) / 1000, 3)


def difference(before, after):
    result = after - before
    return round(result, 6) if isinstance(result, float) else result


def keys(rows):
    return sorted(set().union(*(row.keys() for row in rows)))


class Counters:
    """A missing value or a reset in the middle invalidates that entire counter."""

    def __init__(self):
        self.missing = set()
        self.reset = set()

    def delta(self, rows, key, path):
        values = [row.get(key) for row in rows]
        if None in values:
            self.missing.add(path)
        elif any(b < a for a, b in pairwise(values)):
            self.reset.add(path)
        else:
            return difference(values[0], values[-1])
        return None

    def gauge(self, rows, key, path, op):
        values = [row.get(key) for row in rows]
        if None in values:
            self.missing.add(path)
            return None
        return op(values)


def pg_section(rows, path, counters, timed):
    if not all(rows):
        counters.missing.add(path)
        return None
    if len({row.get("stats_reset") for row in rows}) > 1:
        counters.reset.add(path)
        return None
    result = {}
    for key in keys(rows):
        # Unsupported pg_stat_io operations are always SQL NULL.
        if key == "stats_reset" or all(row.get(key) is None for row in rows):
            continue
        if key.endswith("_time") and not timed:
            result[key] = None
        else:
            result[key] = counters.delta(rows, key, path + "." + key)
    return result


def postgres(full, origin, settings, counters):
    rows = [sample.get("pg", {}) for sample in full]
    result = {}
    for key in ("wal", "checkpointer", "bgwriter"):
        result[key] = pg_section([r.get(key) for r in rows], "pg." + key, counters, True)
    for section in ("database", "io"):
        grouped = [r.get(section) or {} for r in rows]
        if not all(grouped):
            counters.missing.add("pg." + section)
        result[section] = {}
        for key in keys(grouped):
            wal = section == "io" and key in ("wal", "wal_init")
            track = "track_wal_io_timing" if wal else "track_io_timing"
            result[section][key] = pg_section(
                [r.get(key) for r in grouped],
                f"pg.{section}.{key}",
                counters,
                settings.get(track) == "on",
            )

    positions = ("insert_lsn", "write_lsn", "flush_lsn")
    result["start_bytes"] = {key: rows[0].get(key) for key in positions}
    for key in positions:
        result[key] = counters.delta(rows, key, "pg." + key)
    for key, name in (("write_lsn", "max_flush_gap_bytes"), ("insert_lsn", "max_unflushed_bytes")):
        # The LSN functions execute successively. Flush may advance between reads.
        result[name] = (
            max(max(0, r[key] - r["flush_lsn"]) for r in rows)
            if result[key] is not None and result["flush_lsn"] is not None
            else None
        )
    result["segment_changes"] = None
    if counters.delta(rows, "segment", "pg.segment") is not None:
        # Bound the switch by consecutive probes, never guess an exact timestamp.
        result["segment_changes"] = [
            {
                "after_ms": elapsed_ms(a["start_us"], origin),
                "at_ms": elapsed_ms(b["end_us"], origin),
                "segments": b["pg"]["segment"] - a["pg"]["segment"],
            }
            for a, b in pairwise(full)
            if b["pg"]["segment"] != a["pg"]["segment"]
        ]
    return result


def sum_deltas(values):
    """Keep unknown deltas unknown even if another instance reported a value."""
    if None in values:
        return None
    if isinstance(values[0], dict):
        return {key: sum_deltas([row.get(key) for row in values]) for key in keys(values)}
    return round(sum(values), 6)


def instance_totals(storage, full, origin, counters):
    # LSN baselines, peaks and segment boundaries have no cross-instance meaning.
    # Compute deltas first, then combine only independent additive measurements.
    metadata = storage["instances"]
    if not metadata or any(row["instances"].keys() != metadata.keys() for row in full):
        raise ValueError("Incomplete PostgreSQL instance samples")
    instances = {}
    database = {}
    for name, config in metadata.items():
        snapshots = [row["instances"][name] for row in full]
        expected = {owner + "_db" for owner in config["owners"]}
        if database.keys() & expected or any(
            sample["pg"]["database"].keys() != expected for sample in snapshots
        ):
            raise ValueError(f"Unexpected or duplicate databases on {name}")
        local = Counters()
        settings = config["settings"]
        pg = instances[name] = postgres(snapshots, origin, settings, local)
        counters.missing.update(f"{name}.{key}" for key in local.missing)
        counters.reset.update(f"{name}.{key}" for key in local.reset)
        database.update(pg["database"])
        start = pg["start_bytes"]["insert_lsn"]
        size = settings["segment_bytes"]
        pg["segment_offset_bytes"] = start % size if start is not None else None
        pg["remaining_bytes"] = size - start % size if start is not None else None
    aggregate = {
        key: sum_deltas([pg[key] for pg in instances.values()])
        for key in ("insert_lsn", "write_lsn", "flush_lsn", "wal", "io", "bgwriter", "checkpointer")
    }
    aggregate["database"] = database
    return instances, aggregate


def host(full, counters):
    rows = [sample["host"] for sample in full]
    cpu = [row.get("cpu", {}) for row in rows]
    ticks = {key: counters.delta(cpu, key, "host.cpu." + key) for key in keys(cpu)}
    result = {"cpu_pct": None, "iowait_pct": None}
    if not {"user", "system", "idle", "iowait"} <= ticks.keys():
        counters.missing.add("host.cpu")
    elif None not in ticks.values() and (total := sum(ticks.values())):
        result["cpu_pct"] = round(100 * (1 - (ticks["idle"] + ticks["iowait"]) / total), 2)
        result["iowait_pct"] = round(100 * ticks["iowait"] / total, 2)
    psi = [row.get("pressure_us", {}) for row in rows]
    result["pressure_us"] = {
        key: counters.delta(psi, key, "host.pressure_us." + key) for key in ("cpu", "io")
    }
    for key in ("pswpin", "pswpout"):
        result[key] = counters.delta(rows, key, "host." + key)
    for key in ("Dirty", "Writeback"):
        result[key.lower() + "_bytes"] = counters.gauge(
            rows, key, "host." + key, lambda v: {"start": v[0], "max": max(v), "end": v[-1]}
        )
    for key in ("procs_running", "procs_blocked"):
        result[key + "_max"] = counters.gauge(rows, key, "host." + key, max)
    result["available_min_bytes"] = counters.gauge(rows, "MemAvailable", "host.MemAvailable", min)
    return result


def disks(samples, origin, counters):
    out = {}
    devices = [row.get("disk", {}) for row in samples]
    if not all(devices):
        counters.missing.add("disk")
    for name in keys(devices):
        rows = [sample.get(name, {}) for sample in devices]
        prefix = f"disk.{name}"
        if not all(r.get("dev") for r in rows):
            counters.missing.add(prefix)
            continue
        if len({r["dev"] for r in rows}) != 1:
            counters.reset.add(prefix)
            continue
        data = out[name] = {"dev": rows[0]["dev"]}
        for key in (
            "reads",
            "read_ms",
            "writes",
            "write_ms",
            "flushes",
            "flush_ms",
            "io_ms",
            "weighted_ms",
        ):
            data[key] = counters.delta(rows, key, prefix + "." + key)
        for key, field in (("read_bytes", "sectors_read"), ("write_bytes", "sectors_written")):
            sectors = counters.delta(rows, field, prefix + "." + field)
            data[key] = sectors * 512 if sectors is not None else None
        data["in_flight_max"] = counters.gauge(rows, "in_flight", prefix + ".in_flight", max)
        # Rank intervals by total write + flush time, not individual latency.
        # A control window with only boundary samples cannot reveal peaks.
        peaks = []
        if len(rows) > 2 and data["write_ms"] is not None:
            for index, (a, b) in enumerate(pairwise(rows)):
                write = b["write_ms"] - a["write_ms"]
                flush = b["flush_ms"] - a["flush_ms"] if data["flush_ms"] is not None else None
                if write or flush:
                    peaks.append(
                        {
                            "start_ms": elapsed_ms(samples[index]["start_us"], origin),
                            "end_ms": elapsed_ms(samples[index + 1]["start_us"], origin),
                            "write_ms": write,
                            "flush_ms": flush,
                            "writes": b["writes"] - a["writes"]
                            if data["writes"] is not None
                            else None,
                            "flushes": b["flushes"] - a["flushes"]
                            if data["flushes"] is not None
                            else None,
                        }
                    )
        data["peaks"] = sorted(
            peaks, key=lambda p: p["write_ms"] + (p["flush_ms"] or 0), reverse=True
        )[:3]
    return out


def cgroups(full, disk, counters):
    services = [sample.get("cgroups", {}) for sample in full]
    if not all(services):
        counters.missing.add("cgroups")
    result = {}
    known = {data["dev"]: 0 for data in disk.values()}
    for name in keys(services):
        rows = [v.get(name, {}) for v in services]
        prefix = "cgroups." + name
        data = result[name] = {
            key: counters.delta(rows, key, prefix + "." + key) for key in ("cpu_us", "throttled_us")
        }
        io = [r.get("io") for r in rows]
        data.update(read_bytes=None, write_bytes=None)
        if None in io or not known:
            counters.missing.add(prefix + ".io")
            continue
        # The kernel adds a device to io.stat on first access. Empty readable
        # io.stat means no I/O yet. Never sum partition rows with whole devices.
        charged = set(keys(io))
        if charged - known.keys():
            counters.missing.add(prefix + ".unmapped_device")
            if not charged & known.keys():
                continue
        for field, key in (("read_bytes", "rbytes"), ("write_bytes", "wbytes")):
            values = []
            for dev in known:
                device_rows = [v.get(dev, {key: 0}) for v in io]
                delta = counters.delta(device_rows, key, prefix + ".io." + dev + "." + key)
                if delta is not None and key == "wbytes":
                    known[dev] += delta
                values.append(delta)
            if None not in values:
                data[field] = sum(values)
    for data in disk.values():
        # Disk completions and cgroup charging have different timing. Report
        # either direction of the discrepancy, never assign it to Kafka.
        if data["write_bytes"] is not None:
            residual = data["write_bytes"] - known[data["dev"]]
            data["unassigned_write_bytes"] = max(0, residual)
            if residual < 0:
                data["excess_cgroup_write_bytes"] = -residual
        else:
            data["unassigned_write_bytes"] = None
    return result


def cost(samples, duration, probe):
    widths = sorted(r["end_us"] - r["start_us"] for r in samples)
    background = not probe
    periodic = len(samples) - 1 if background else sum("phase" not in r for r in samples)
    return {
        "samples": len(samples),
        "full_samples": sum("host" in r for r in samples),
        "interval_us": 1_000_000 if background else probe["interval_us"],
        "observed_hz": round(periodic * 1_000_000 / duration, 2),
        "max_gap_us": max(b["start_us"] - a["start_us"] for a, b in pairwise(samples)),
        "p95_sample_us": widths[ceil(len(widths) * 0.95) - 1],
        "max_sample_us": widths[-1],
        "whole_probe_missed": probe.get("missed"),
        "whole_probe_local_cpu_us": probe.get("local_sampling_cpu_us"),
    }


def totals(storage, start="offer", end="responses"):
    """Prefer labelled boundaries, falling back to the nearest complete sample.

    CPU percentages use the whole host. LSN fields are deltas in bytes from
    start_bytes. Unassigned bytes include any missing cgroup observations.
    """
    counters = Counters()
    phases = storage["phases"]
    full = [row for row in storage["samples"] if "host" in row]
    if not full or start not in phases or end not in phases or phases[end] <= phases[start]:
        raise ValueError("Missing or unordered storage boundaries")

    def boundary(name):
        for row in full:
            if row.get("phase") == name:
                return row["start_us"]
        return min((r["start_us"] for r in full), key=lambda at: abs(at - phases[name]))

    begin, finish = boundary(start), boundary(end)
    if finish <= begin:
        raise ValueError("Distinct full storage samples required")
    samples = [r for r in storage["samples"] if begin <= r["start_us"] <= finish]
    if any(b["start_us"] <= a["start_us"] for a, b in pairwise(samples)):
        raise ValueError("Unordered storage samples")
    full = [r for r in samples if "host" in r]
    result = {
        "seconds": (finish - begin) / 1e6,
        "boundary_error_us": [begin - phases[start], finish - phases[end]],
        "cost": cost(samples, finish - begin, storage.get("cost", {})),
        "host": host(full, counters),
        "disk": disks(samples, phases[start], counters),
    }
    if "instances" in storage:
        result["instances"], result["pg"] = instance_totals(storage, full, phases[start], counters)
    elif any("pg" in r for r in full):
        result["pg"] = postgres(full, phases[start], storage.get("settings", {}), counters)
    if any("cgroups" in r for r in full):
        result["cgroups"] = cgroups(full, result["disk"], counters)
    result["missing"] = sorted(counters.missing)
    result["reset"] = sorted(counters.reset)
    return result

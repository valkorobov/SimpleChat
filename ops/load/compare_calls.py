"""Summarize paired MacBook runs from idle.py, browser_calls.py and calls.py."""

import argparse
import json
import math
import re
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median

from check import violations

PROFILES = ("off", "on", "direct", "relay", "text", "stress")
ROLES = {"a": ("realtime",), "b": ("realtime", "calls")}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def total(values):
    values = list(values)
    return None if None in values else sum(values)


def cpu(usage, stack, roles):
    require(("calls" in usage) == ("calls" in roles), "wrong owner")
    require(abs(sum(usage.values()) - stack) < 0.02, "incomplete CPU counters")
    return {"stack_cpu_pct": stack, "realtime_calls_cpu_pct": sum(usage[r] for r in roles)}


def cgroup_memory(counters, roles, missing, *, stack=False):
    """Only add a memory field when every selected container reported it."""

    def mib(name, services, field):
        readings = [(counters.get(role) or {}).get(field) for role in services]
        require(all(n is None or (type(n) is int and n >= 0) for n in readings), "invalid " + field)
        if None in readings:
            missing[name] += readings.count(None)
            return None
        return sum(readings) / 2**20

    values = {"realtime_calls_anon_mib": mib("realtime_calls_anon_mib", roles, "anon")}
    if stack:
        for field in ("memory.current", "anon", "file"):
            key = "stack_" + field + "_mib"
            values[key] = mib(key, counters, field)
    return values


def idle(path, report, roles, missing):
    (run,) = report["runs"]
    require(
        report["seconds"] == 90 and report["conditions"] == {"clients": 0, "wss": 0},
        "expected one 90s idle window without clients",
    )
    (prefix,) = [
        name.removesuffix("realtime-1")
        for name in run["containers"]
        if name.endswith("-realtime-1")
    ]
    rows = {
        name.removeprefix(prefix).removesuffix("-1"): data
        for name, data in run["containers"].items()
    }
    values = cpu({r: row["cpu_percent"] for r, row in rows.items()}, run["cpu_percent"], roles)
    memory = {r: (row.get("memory_bytes") or {}).get("end") for r, row in rows.items()}
    values.update(cgroup_memory(memory, roles, missing, stack=True))
    pss = []
    for role in roles:
        raw = path.with_name(f"{path.stem}-{role}.mem").read_text()
        samples = re.findall(r"^Pss:\s+(\d+) kB$", raw, re.MULTILINE)
        require(len(samples) <= 1, "expected one server process per role")
        pss.append(int(samples[0]) / 1024 if samples else None)
    values["realtime_calls_pss_mib"] = total(pss)
    first, last = (
        int(line.removeprefix("total_commands_processed:"))
        for line in path.with_suffix(".redis").read_text().splitlines()
    )
    require(last >= first, "Redis counter reset")
    transactions = run["postgres"]["transactions"]
    require(len(transactions) == 7, "expected seven databases")
    values.update(
        redis_commands=last - first,
        transactions=sum(transactions.values()),
        wal_bytes=run["postgres"]["wal_bytes"],
    )
    host = {
        key: report[key]
        for key in (
            "system",
            "release",
            "architecture",
            "logical_cpus",
            "docker_server",
            "sample_interval",
        )
    }
    return run["started_utc"], host, set(rows), values


def resources(phase, roles, key):
    values = cpu(phase["cpu_percent"], phase["stack_cpu_percent"], roles)
    memory = phase[key]
    require(set(memory) == set(roles), "wrong memory probes")
    values["realtime_calls_pss_mib"] = total(memory[r]["pss_end_mib"] for r in roles)
    values["sum_peak_rss_mib"] = sum(memory[r]["peak_mib"] for r in roles)
    return values


def browser(report, route, roles):
    require(report["ok"] and report["owner"] == roles[-1], "failed browser run or wrong owner")
    require([p["name"] for p in report["phases"]] == ["chat", "audio", "video"], "missing phase")
    for phase in report["phases"]:
        name = phase["name"]
        data = phase["resources"]
        require(phase["ok"] and data["complete"], "incomplete browser measurement")
        require(len(phase["messages"]) == report["seconds_per_phase"] > 0, "missing messages")
        values = resources(data, roles, "rss")
        for field in ("ack_ms", "delivery_ms"):
            values[field] = [m[field] for m in phase["messages"]]
        if name != "chat":
            peers = phase["peers"]
            require(len(peers) == 2 and all(p["route"] == route for p in peers), "wrong ICE route")
            for field in ("create_to_hint_ms", "reconnect_ms"):
                values[field] = [phase[field]]
            metrics = ("connected", "audio", "video") if name == "video" else ("connected", "audio")
            for key in metrics:
                field = f"accept_to_{key}_ms"
                values[field] = [peer[field] for peer in peers]
        yield name, set(data["cpu_percent"]), values


def stress(report, active, roles, missing):
    require(
        report["profile"] == "stress"
        and not report.get("failure")
        and not report["http_failures"]
        and not report["violations"]
        and not list(violations(report)),
        "failed stress checks",
    )
    require(
        report["active_call"] is active
        and report["call_attempts"] == report["call_completed"] == int(active),
        "wrong call count",
    )
    values = resources(report["resources"], roles, "memory")
    values.update(cgroup_memory(report.get("cgroup_memory_bytes") or {}, roles, missing))
    for phase in ("steady", "burst"):
        for metric in ("send", "display", "list", "history"):
            key = phase + "." + metric
            values[key + "_p95_ms"] = report["milliseconds"][key]["p95"]
    if active:
        for key in ("call.create_hint", "call.accept_to_answer", "call.reconnect"):
            sample = report["milliseconds"][key]
            require(sample["n"] == 1, "missing signaling metric")
            values[key + "_ms"] = [sample["p95"]]
    return values


def describe(series, ranges):
    def stats(runs):
        if None in runs:
            return None
        if isinstance(runs[0], list):
            raw = sorted(n for run in runs for n in run)
            return {
                "n": len(raw),
                "median": round(median(raw), 3),
                "p95": round(raw[math.ceil(0.95 * len(raw)) - 1], 3),
            }
        if ranges:
            return [round(n, 3) for n in (median(runs), min(runs), max(runs))]
        return round(median(runs), 3)

    result = {v: stats(runs) for v, runs in series.items()}
    if all(value is not None and not isinstance(value, dict) for value in result.values()):
        result["delta"] = round(
            median(b - a for a, b in zip(series["a"], series["b"], strict=True)), 3
        )
    return result


def compare(directory, pairs=3):
    require(pairs > 0, "expected at least one pair")
    seen, settings = set(), {}
    rows = defaultdict(lambda: defaultdict(lambda: {"a": [], "b": []}))
    missing = defaultdict(lambda: {"a": Counter(), "b": Counter()})

    def fixed(key, value):
        require(settings.setdefault(key, value) == value, f"inconsistent {key}")

    def add(version, name, services, measurements):
        fixed("load_services" if name in ("text", "stress") else "services", services - {"calls"})
        for key, value in measurements.items():
            samples = value if isinstance(value, list) else [value]
            if value is not None or not key.endswith("_mib"):
                require(all(math.isfinite(n) and n >= 0 for n in samples), "invalid " + key)
            rows[name][key][version].append(value)

    for i in range(1, pairs + 1):
        for version, roles in ROLES.items():
            for profile in PROFILES:
                path = directory / f"{version}-{profile}{i}.json"
                try:
                    report = json.loads(path.read_text())
                    if profile in ("off", "on"):
                        stamp, host, services, values = idle(
                            path, report, roles, missing[profile][version]
                        )
                        fixed("host", host)
                        add(version, profile, services, values)
                    elif profile in ("direct", "relay"):
                        fixed("browser_seconds", report["seconds_per_phase"])
                        for phase, services, values in browser(report, profile, roles):
                            add(version, profile + "." + phase, services, values)
                        stamp = report["phases"][0]["started_at_ms"]
                    else:
                        fixed("smoke", report["smoke"])
                        fixed("source_" + version, report["backend_sha256"])
                        values = stress(
                            report, profile == "stress", roles, missing[profile][version]
                        )
                        add(version, profile, set(report["resources"]["cpu_percent"]), values)
                        stamp = report["finished_utc"]
                    require(stamp and stamp not in seen, "duplicate run")
                    seen.add(stamp)
                except (KeyError, OSError, TypeError, ValueError, IndexError) as error:
                    raise ValueError(f"{path.name}: {error}") from error
    return {
        "pairs": pairs,
        "missing_cgroup_samples": {
            phase: counts for phase, counts in missing.items() if any(counts.values())
        },
        "host": settings["host"],
        "containers": {
            key: {"a": len(settings[key]), "b": len(settings[key]) + 1}
            for key in ("services", "load_services")
        },
        "browser_seconds": settings["browser_seconds"],
        "stress_smoke": settings["smoke"],
        "ranges": ["median", "min", "max"],
        "phases": {
            name: {key: describe(data, ranges=True) for key, data in metrics.items()}
            for name, metrics in rows.items()
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--pairs", type=int, default=3)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        result = json.dumps(compare(args.directory, args.pairs), ensure_ascii=False, indent=2)
        if args.output:
            args.output.write_text(result + "\n")
        else:
            print(result)
    except (OSError, ValueError) as error:
        parser.error(str(error))

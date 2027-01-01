"""Summarize six ABBA pairs without publishing messages, API traffic or identifiers."""

import argparse
import json
from pathlib import Path
from statistics import median

MIXED = ("A1", "B1", "B2", "A2", "A3", "B3", "B4", "A4", "A5", "B5", "B6", "A6")
LATENCY = ("send", "display", "list")


def job(data):
    return {
        key: data[key]
        for key in ("wall_s", "reuse_ms", "polls", "wait_s", "job_s", "overlap_s")
        if key in data
    }


def window(row):
    duration = row["duration_s"]
    memory = row["pss"]["services"]["transcription"]
    host = row["host"]
    result = {
        "wss": row["wss"],
        "stack_cpu_pct": round(row["cpu_s"]["stack"] * 100 / duration, 3),
        "worker_cpu_pct": round(row["cpu_s"]["transcription"] * 100 / duration, 3),
        "worker_peak_mib": memory["peak_mib"],
        "worker_end_mib": memory["end_mib"],
        "free_min_mib": round(host["mem_available_min_bytes"] / 2**20, 2),
        "max_c": host["temperature_max_mC"] / 1000,
        "swap_pages": [host["pswpin_pages"], host["pswpout_pages"]],
        "errors": {k: v for k, v in row["errors"].items() if type(v) is int},
        "http_503": sum(o.get("503", 0) for o in row.get("operations", {}).values()),
    }
    # The first snapshot following close() also contains disconnect failures.
    # Preserve that gap separately from the workload and steady idle intervals.
    if row["phase"] == "idle" and "between" in row:
        between = row["between"]
        result["before_idle"] = {k: between.get(k, 0) for k in ("requested", "renewed", "failed")}
        for method in ("renew", "disconnect"):
            samples = between["ms"].get(method)
            if samples:
                result["before_idle"][method] = {k: samples[k] for k in ("n", "p50", "p95")}
    if row["phase"] == "mixed":
        if row["rate"] != 5 or row["seconds"] != 60 or row["wss"] != 102:
            raise ValueError("Unexpected workload")
        result.update(
            accepted=row["accepted"],
            delivered=row["delivered"],
            retries=row["retries"],
            reads=[row["operations"].get(op, {}).get("200", 0) for op in ("list", "history")],
            p95_ms={k: row["milliseconds"][k]["p95"] for k in (*LATENCY, "history", "schedule")},
        )
        if "transcription" in row:
            result["transcription"] = job(row["transcription"])
    return result


def compare(report):
    rows = report["windows"]
    storage = report["storage"]
    limit, period = map(int, report["quota"].split())
    if not (
        report["series"] == "transcription"
        and report["complete"]
        and report["connections"] == 102
        and report["voice_count"] == 11
        and report["smoke"]["deleted"]
        and len(report["queue"]) == 2
        and limit / period == 0.75
        and all(storage[key] for key in ("cleaned", "reference_unchanged", "guarded"))
        and tuple(rows) == ("idle", "connect", "stable", *MIXED, "idle_after")
    ):
        raise ValueError("Incomplete, unguarded or incompatible experiment")
    windows = {name: window(row) for name, row in rows.items()}
    for name in MIXED:
        if ("transcription" in windows[name]) != name.startswith("B"):
            raise ValueError("Wrong audio distribution")
    changes = {metric: [] for metric in LATENCY}
    jobs = []
    for i in range(1, 7):
        a, b = windows[f"A{i}"], windows[f"B{i}"]
        jobs.append(b["transcription"])
        for metric, deltas in changes.items():
            deltas.append((b["p95_ms"][metric] / a["p95_ms"][metric] - 1) * 100)
    typical = {key: median(values) for key, values in changes.items()}
    checks = {
        "workload": report["passed"]
        and all(not w["errors"] and not w["http_503"] for w in windows.values())
        and all(
            windows[name]["delivered"] == windows[name]["accepted"] == 300
            and windows[name]["reads"] == [60, 60]
            and windows[name]["retries"] == 60
            for name in MIXED
        ),
        "overlap": all(j["overlap_s"] > 0 for j in jobs),
        "latency": all(value <= 10 + 1e-9 for value in typical.values()),
        "idle": all(
            windows[name]["worker_cpu_pct"] <= 1 and windows[name]["worker_peak_mib"] <= 200
            for name in ("idle", "idle_after")
        ),
        "time_to_text": median(j["wall_s"] for j in jobs) <= 30,
    }
    return {
        "checks": checks,
        "pass": all(checks.values()),
        "cleaned": storage["cleaned"],
        "reference_unchanged": storage["reference_unchanged"],
        "quota_cores": limit / period,
        "idle_off_cpu_pct": report["idle_off_cpu_pct"],
        "smoke": job(report["smoke"]),
        "deleted": report["smoke"]["deleted"],
        "paired_delta_pct": {k: [round(d, 2) for d in v] for k, v in changes.items()},
        "median_delta_pct": {k: round(v, 2) for k, v in typical.items()},
        "median_30s": {k: round(median(j[k] for j in jobs), 3) for k in jobs[0]},
        "queue": [job(item) for item in report["queue"]],
        "single": job(report["single"]),
        "long": job(report["long"]),
        "windows": windows,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    print(json.dumps(compare(json.loads(args.report.read_text())), indent=2, allow_nan=False))

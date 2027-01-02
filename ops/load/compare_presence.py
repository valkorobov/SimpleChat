"""Validate archived Python/Go Presence pairs and derive per-window metrics."""

import argparse
import json
import re
from pathlib import Path
from statistics import median


def validate(name, run):
    match = re.fullmatch(r"(main|fast|control|scout)([1-6])([AB])", name)
    if not match or match[1] != run["series"]:
        raise ValueError(f"{name}: unknown series")
    impl = {"A": "python", "B": "go"}[match[3]]
    store = run["storage"]
    if (
        run["presence"]["impl"] != impl
        or run["owner"] != ("identity" if match[1] == "control" else "session")
        or store["images"]["presence"] != run["presence"]["image"]
        or ("presence" in store["binary_sha256"]) != (impl == "go")
        or not all(store.get(k) for k in ("cleaned", "reference_unchanged", "guarded"))
        or store["topology"] != "shared"
    ):
        raise ValueError(f"{name}: incorrect deployment or failed safety checks")
    windows = run["windows"]
    if not run["complete"] or (
        run.get("connections") != 102
        and (not run["passed"] or any(w["errors"] for w in windows.values()))
    ):
        raise ValueError(f"{name}: failed window")
    if match[1] == "scout":
        return
    if run["seed"]["accepted"] != 50 or windows["idle"]["duration_s"] < 90:
        raise ValueError(f"{name}: incomplete seed or idle")
    seconds = 180 if match[1] == "main" else 65
    connections = run["connections"]
    stable = windows["stable"]
    if (
        connections not in (300, 102)
        or stable["wss"] != connections
        or stable["states"] != {"empty": connections - 100, "online": 100}
        or stable["duration_s"] < seconds
        or stable.get("distinct_ping", stable["rpc"].get("distinct")) != connections
        or stable.get("minimum_pongs", stable["rpc"].get("minimum_per_id", 0)) < seconds // 12 - 1
        or stable["rpc"]["renewed"] != stable["rpc"]["requested"]
        or stable["read_reasons"].get("periodic", 0) < (seconds // 60) * connections * 0.95
        or stable["visits"]["redis"] != connections
        or stable["visits"]["missing_or_stale"]
        or stable["visits"]["stale"]
    ):
        raise ValueError(f"{name}: incomplete foreground activity")
    if match[1] != "fast" and windows["large"]["milliseconds"]["large"]["n"] != 120:
        raise ValueError(f"{name}: missing large snapshots")
    if match[1] == "control":
        if windows["legacy"]["wss"] != connections or any(windows["legacy"]["rpc"].values()):
            raise ValueError(f"{name}: invalid legacy control")
        return
    rate = 10 if match[1] == "fast" else 5
    mixed = windows[f"mixed{rate}"]
    if (
        mixed["wss"] != connections
        or mixed["accepted"] != 60 * rate
        or mixed["delivered"] != 60 * rate
        or mixed["retries"] != 60
        or any(mixed["queues"]["lag"].values())
        or any(sum(mixed["operations"][k].values()) != 60 for k in ("list", "history"))
        or (
            not mixed["errors"]
            and any(mixed["operations"][k].get("200") != 60 for k in ("list", "history"))
        )
    ):
        raise ValueError(f"{name}: incorrect message or read count")
    if (
        match[1] == "main"
        and not windows["transition"]["errors"]
        and any(
            windows["transition"]["milliseconds"][key]["n"] != 50 for key in ("online", "offline")
        )
    ):
        raise ValueError(f"{name}: incomplete transition checks")


def metrics(window):
    phase = window["phase"]
    result = {}
    pss = window["pss"]
    for service in ("presence", "stack"):
        memory = pss["stack"] if service == "stack" else pss["services"][service]
        result[service + "_mib"] = memory["end_mib"]
        result[service + "_cpu_pct"] = window["cpu_s"][service] * 100 / window["duration_s"]
        units = {
            "stable": window["rpc"].get("renewed"),
            "mixed": window.get("accepted"),
            "large": window.get("operations", {}).get("presence", {}).get("200"),
        }.get(phase)
        if units:
            result[service + "_cpu_s_1k"] = window["cpu_s"][service] * 1000 / units
    for key in (
        "presence",
        "online",
        "offline",
        "large",
        "send",
        "display",
        "list",
        "history",
        "ready",
        "first_snapshot",
    ):
        if sample := window.get("milliseconds", {}).get(key):
            result[key + "_p95_ms"] = sample["p95"]
    for key, sample in window["rpc"].get("ms", {}).items():
        result[key + "_rpc_p95_ms"] = sample["p95"]
    for service in ("chat", "identity", "session", "realtime", "redis", "db"):
        result[service + "_cpu_pct"] = window["cpu_s"][service] * 100 / window["duration_s"]
        result[service + "_mib"] = pss["services"][service]["end_mib"]
    for name in ("transactions", "wal_bytes"):
        result[name] = window["database"][name]
    return result


def compare(rows):
    a, b = zip(*rows, strict=True)
    absolute = [y - x for x, y in rows]
    relative = [100 * (y - x) / x for x, y in rows if x]
    return {
        "pairs": len(rows),
        "python": round(median(a), 4),
        "go": round(median(b), 4),
        "delta": round(median(absolute), 4),
        "range": [round(min(absolute), 4), round(max(absolute), 4)],
        "delta_pct": round(median(relative), 3) if len(relative) == len(rows) else None,
        "lower": sum(d < 0 for d in absolute),
        "by_pair": [round(d, 4) for d in absolute],
    }


def pairs(runs, *, include_failed=False):
    # Compare root filesystem layers rather than mutable tags or build attestations.
    identities = {}
    data = {}
    for name, run in sorted(runs.items()):
        validate(name, run)
        if run["series"] == "scout":
            continue
        store = run["storage"]
        for key, value in {
            "python": run["python_source"],
            "connections": run["connections"],
            "db": store["instances"],
            "offline": run["offline_arm64"],
            "binaries": {k: v for k, v in store["binary_sha256"].items() if k != "presence"},
            "images": {k: v for k, v in store["rootfs_sha256"].items() if k != "presence"},
            name[-1]: (run["presence"]["source_sha256"], store["binary_sha256"].get("presence")),
        }.items():
            if identities.setdefault(key, value) != value:
                raise ValueError(f"{name}: changed {key} between runs")
        if name[:-1] + ("B" if name.endswith("A") else "A") not in runs:
            raise ValueError(f"{name}: missing paired run, save separately with --attempt")
        if not name.endswith("A"):
            continue
        b = runs[name[:-1] + "B"]
        if run["windows"].keys() != b["windows"].keys():
            raise ValueError("Mismatched scenarios")
        for window, first in run["windows"].items():
            # Only reduced, exploratory runs may retain valid windows from
            # an otherwise failed run. Never compare a single side of a pair.
            if not include_failed and (first["errors"] or b["windows"][window]["errors"]):
                continue
            x, y = metrics(first), metrics(b["windows"][window])
            prefix = "" if run["connections"] == 300 else "reduced."
            group = data.setdefault(prefix + run["series"] + "." + window, {})
            for key in x.keys() & y.keys():
                if x[key] is not None and y[key] is not None:
                    group.setdefault(key, []).append((x[key], y[key]))
    return {
        k: {metric: compare(values) for metric, values in sorted(rows.items())}
        for k, rows in data.items()
    }


def evaluate(comparison):
    # Positive gates require all six primary pairs; no partial series can pass.
    requirements = {}
    for phase in ("idle", "stable"):
        row = comparison.get("main." + phase, {}).get("presence_mib")
        if not row or row["pairs"] != 6:
            return {"complete": False}
        requirements[phase + "_memory"] = (
            row["delta"] <= -40 and sum(v <= -40 for v in row["by_pair"]) >= 4
        )
    for phase, metrics_to_check in {
        "stable": {"presence_cpu_s_1k": 5, "stack_cpu_pct": 5, "presence_p95_ms": 10},
        "mixed5": {
            "stack_cpu_pct": 5,
            "presence_p95_ms": 10,
            "send_p95_ms": 10,
            "list_p95_ms": 10,
            "display_p95_ms": 10,
            "history_p95_ms": 10,
        },
        "transition": {"online_p95_ms": 10, "offline_p95_ms": 10},
        "large": {"large_p95_ms": 10, "stack_cpu_pct": 5},
    }.items():
        for key, limit in metrics_to_check.items():
            row = comparison.get("main." + phase, {}).get(key)
            if not row or row["pairs"] != 6 or row["delta_pct"] is None:
                return {"complete": False}
            requirements[phase + "." + key] = row["delta_pct"] <= limit
    return {"complete": True, "passed": all(requirements.values()), "checks": requirements}


def recalculate(archive):
    runs = archive["runs"]
    summary = pairs(runs)
    report = {
        "main": evaluate(summary),
        "comparison": summary,
        "runs": runs,
        "attempts": archive["attempts"],
    }
    if any(run.get("connections") == 102 and not run["passed"] for run in runs.values()):
        report["including_failed_windows"] = pairs(runs, include_failed=True)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    options = parser.parse_args()
    if options.archive.resolve() == options.output.resolve():
        parser.error("Write the recalculated report to a different file")
    report = recalculate(json.loads(options.archive.read_text()))
    options.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report["main"], indent=2))

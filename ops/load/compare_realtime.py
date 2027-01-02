"""Summarize Go Realtime measurements and read archived paired comparisons."""

import argparse
import json
import re
from collections import defaultdict
from pathlib import Path
from statistics import median

ROLES = ("realtime", "identity", "session")
PAIRS = ("AB", "BC", "AC")
NAME = re.compile(r"(scout|legacy|main|fast|reconnect)(102|300)-([1-6])([ABC])?")
DIAGNOSTICS = {"preflight-only", "setup-only-A", "setup-only-B"}


def verified_workload(report):
    """Only completed traffic runs are eligible, even if a diagnostic passed."""
    storage = report.get("storage", {})
    io = storage.get("io", {})
    if (
        report.get("complete") is not True
        or report.get("recovered")
        or "error" in report
        or {"safety_stop", "reference_failure", "cleanup_error"} & storage.keys()
        or "stop" in io
        or io.get("missed")
    ):
        return False
    if "mode" not in report and "preparation" not in report:
        # Older archives predate paced setup and contain per-window results.
        return True

    # Keep historical archives readable without the pilot's runtime dependencies.
    from io_guard import POLICY
    from pilot_setup import PROFILE

    setup = report.get("preparation")
    if (
        report.get("mode") != "workload"
        or report.get("passed") is not True
        or not isinstance(setup, dict)
        or "interrupted_at" in setup
        or setup.get("verified") != PROFILE
        or setup.get("messages_before_load") != PROFILE["messages"] + 50
    ):
        return False
    config = setup.get("config")
    return (
        isinstance(config, dict)
        and config.get("profile") == PROFILE
        and all(
            type(config.get(key)) is int and config[key] > 0
            for key in (
                "version",
                "batch_size",
                "rows_per_second",
                "health_interval_s",
                "health_timeout_s",
            )
        )
        and isinstance(config.get("io"), dict)
        and POLICY.keys() <= config["io"].keys()
        and ("policy" not in io or io["policy"] == config["io"])
    )


def deployment(report):
    # Old archives store the deployment letter. Current runs have a fixed deployment.
    variant = report.get("variant")
    rt = report["realtime"]
    storage = report["storage"]
    binary = storage["binary_sha256"]
    if not (
        report["complete"]
        and all(storage.get(k) for k in ("guarded", "cleaned", "reference_unchanged"))
        and storage["topology"] == "shared"
        and report["session"]["session_pool_limits"] == {"identity": 7, "session": 8}
        and report["session"]["session"] == "go"
        and rt.get("variant") == variant
        and (variant is not None or rt["impl"] == "go")
        and rt["owner"] == ("session" if variant in (None, "C") else "identity")
        and rt["image"] == storage["images"]["realtime"]
        and ("realtime" in binary) == (variant != "A")
        and report["seed"]["accepted"] == 50
        and not report["seed"]["errors"]
    ):
        raise ValueError("Invalid deployment or incomplete safety checks")
    for w in report["windows"].values():
        owner = "identity" if variant in (None, "C") else "session"
        if w["owner"] != rt["owner"] or w["rpc"].get(owner + "_active", 0):
            raise ValueError("Unexpected active routing")
    # Image IDs can differ due to attestations. Compare actual content.
    invariant = {
        "source": report["python_source"],
        "binary": {k: v for k, v in binary.items() if k != "realtime"},
        "layers": {k: v for k, v in storage["rootfs_sha256"].items() if k != "realtime"},
        "preparation": report.get("preparation", {}).get("config"),
    }
    return invariant, binary.get("realtime")


def metrics(window, combined=ROLES):
    cpu = window["cpu_s"]
    memory = window["pss"]
    wss = window["wss_seconds"]
    delivered = window.get("delivered", 0)
    result = {}
    for service in (*cpu, "combined"):
        roles = combined if service == "combined" else (service,)
        seconds = sum(cpu[k] for k in roles)
        result[service + "_cpu_pct"] = seconds * 100 / window["duration_s"]
        if wss:
            result[service + "_cpu_per_1k_wss_s"] = seconds * 1000 / wss
        if delivered:
            result[service + "_cpu_per_1k_messages"] = seconds * 1000 / delivered
        for label in ("start_mib", "end_mib", "peak_mib"):
            if service == "combined" and label == "peak_mib":
                continue
            values = [
                (memory["stack"] if role == "stack" else memory["services"][role])[label]
                for role in roles
            ]
            if None not in values:
                result[service + "_" + label] = sum(values)
    for name, row in window.get("milliseconds", {}).items():
        if row.get("n"):
            result[name + "_p95_ms"] = row["p95"]
    if wss:
        result["checks_per_wss_s"] = window["rpc"]["realtime_active_checks"] / wss
    for name in ("active", "readers"):
        calls = window["rpc"]["realtime_" + name]
        if calls:
            result[name + "_batch"] = window["rpc"]["realtime_" + name + "_checks"] / calls
    return {k: round(v, 5) for k, v in result.items()}


def comparable(run, phase):
    window = run["windows"].get(phase)
    if not window or window["errors"] or run["extra_rows"]:
        return False
    if phase == "idle":
        return window["seconds"] == 90 and window["wss"] == 0
    count = window["requested"] if run["series"] in ("legacy", "scout") else run["connections"]
    if window["wss"] != count or window["first_loss_s"] is not None:
        return False
    if phase == "connect":
        return (
            window["seconds"] == 60
            and window["sockets"].get("attempted") == window["sockets"].get("ready") == count
            and window["read_reasons"].get("ready") == count
        )
    if phase == "stable":
        duration = 180 if run["series"] == "main" else 65
        return (
            window["seconds"] == duration
            and window["minimum_live"] == count
            and window["distinct_ping"] == count
            and window["read_reasons"].get("periodic", 0) >= count * (duration // 60)
        )
    if phase == "mixed":
        expected = 600 if run["series"] == "fast" else 300
        # Every twentieth message goes to the group. Two group members are
        # online at 102 WSS and all 200 are online at 300 WSS.
        hints = 2 * expected + (count - 102) * (expected // 20)
        return (
            window["seconds"] == 60
            and window["accepted"] == window["delivered"] == expected
            and window["retries"] == 60
            and window["minimum_live"] == count
            and window["sockets"]["hints_covered"] == window["sockets"]["hints_expected"] == hints
            and all(window["operations"].get(op, {}).get("200") == 60 for op in ("list", "history"))
            and not any(window["queues"]["lag"].values())
        )
    if phase == "transition":
        return window["seconds"] == 60 and window["sockets"].get("ready") == 100
    return True


def compare(runs):
    blocks = defaultdict(dict)
    samples = defaultdict(list)
    signatures = {}
    for name, run in runs.items():
        match = NAME.fullmatch(name)
        if not match or (run["series"], str(run["connections"]), run.get("variant")) != (
            match[1],
            match[2],
            match[4],
        ):
            raise ValueError("Unexpected run name: " + name)
        if not verified_workload(run):
            continue
        base, binary = deployment(run)
        key = match[1] + match[2]
        for field, value in (("common", base), ("go", binary)):
            if value and signatures.setdefault((key, field), value) != value:
                raise ValueError("Different builds or preparation within series: " + name)
        if match[4] is None:
            for phase, window in run["windows"].items():
                if comparable(run, phase):
                    for metric, value in metrics(window).items():
                        samples[key, phase, metric].append(value)
        elif run["series"] in ("main", "fast"):
            blocks[key, match[3]][match[4]] = run
    pairs = defaultdict(list)
    for (key, _), block in blocks.items():
        for left, right in PAIRS:
            if left not in block or right not in block:
                continue
            a, b = block[left], block[right]
            for phase in ("idle", "connect", "stable", "mixed", "transition"):
                if not comparable(a, phase) or not comparable(b, phase):
                    continue
                x, y = (metrics(run["windows"][phase]) for run in (a, b))
                for metric in sorted(x.keys() & y.keys()):
                    diff = y[metric] - x[metric]
                    if metric.endswith("_mib"):
                        change = diff
                    elif x[metric]:
                        change = 100 * diff / x[metric]
                    else:
                        continue
                    pairs[key, right + "-vs-" + left, phase, metric].append(change)
    result = {}
    for (key, phase, metric), values in samples.items():
        result.setdefault(key, {}).setdefault("go", {}).setdefault(phase, {})[metric] = {
            "n": len(values),
            "median": round(median(values), 3),
            "min": min(values),
            "max": max(values),
        }
    for (key, pair, phase, metric), values in pairs.items():
        result.setdefault(key, {}).setdefault(pair, {}).setdefault(phase, {})[metric] = {
            "n": len(values),
            "improved": sum(v < 0 for v in values),
            "median": round(median(values), 3),
            "min": round(min(values), 3),
            "max": round(max(values), 3),
        }
    return result


def archive(source, pattern=NAME):
    if not source.is_dir():
        return json.loads(source.read_text())

    def load(directory):
        data = {}
        for path in sorted(directory.glob("*.json")):
            if not pattern.fullmatch(path.stem) and path.stem not in DIAGNOSTICS:
                raise ValueError(f"Unexpected result file: {path.name}")
            data[path.stem] = json.loads(path.read_text())
        return data

    # Keep unsuccessful, superseded or interrupted runs available for review
    # without using them as independent blocks in the paired comparison.
    attempts = {
        directory.name: load(directory)
        for directory in sorted((source / "attempts").glob("*"))
        if directory.is_dir()
    }
    runs = load(source)
    evidence = {"runs": runs, "attempts": attempts}
    diagnostics = {name: runs.pop(name) for name in sorted(DIAGNOSTICS) if name in runs}
    if diagnostics:
        evidence["diagnostics"] = diagnostics
    return evidence


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--archive", type=Path)
    args = parser.parse_args()
    evidence = archive(args.source)
    if not evidence["runs"] and not evidence.get("diagnostics"):
        parser.error("No attempts found")
    changes = compare(evidence["runs"])
    if args.archive:
        args.archive.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(changes, indent=2))

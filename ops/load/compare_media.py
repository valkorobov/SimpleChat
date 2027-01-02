"""Recalculate historical Python/Go Media pairs offline from an archive or original reports."""

import argparse
import hashlib
import json
import statistics
from pathlib import Path

ORDER = ("python", "go", "go", "python") * 3
OBJECTS = {
    "idle": 0,
    "single": 100,
    "parallel": 100,
    "large": 3,
    "burst": 4,
    "residual": 0,
    "copy": 20,
    "cancel": 20,
    "text": 0,
    "mixed": 30,
}
SCANNED = {"single", "parallel", "large", "burst", "mixed"}
MIB = 1024**2


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def read(path):
    return json.loads(path.read_text())


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def write(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, allow_nan=False, ensure_ascii=False) + "\n")
    tmp.replace(path)


def validate(d, impl):
    check(d["impl"] == impl and not d["quick"] and d["complete"], "Incomplete or calibration arm")
    check(
        d["project"]["cleaned"] and d["project"]["images"]["media"] == d["image"],
        "Cleanup or worker image unverified",
    )
    check(d["poll_interval_ms"] == 50, "Different polling interval")
    validate_windows(d, d["project"]["images"].keys())


def validate_windows(d, roles):
    check(
        d["verified"]["dlq"] == 0 and d["verified"]["cancelled"] == 20,
        "Unexpected DLQ or cancellation count",
    )
    check(d["verified"]["jobs"] == 1 + sum(OBJECTS.values()) + 2, "Missing jobs")
    # 260 original inputs, 260 attached objects and 103 previews (80 from
    # the two batches, 12 from mixed, one source photo and ten copies).
    check(d["verified"]["objects"] == 623, "Unexpected MinIO object count")
    drain = d["verified"]["drain"]
    check(
        drain["outbox"] == 0 and drain["lag"] and not any(drain["lag"].values()),
        "Undrained queues",
    )
    check(d["windows"].keys() == OBJECTS.keys(), "Different scenarios")
    for name, w in d["windows"].items():
        m = w["metrics"]
        memory = m["memory"]
        check(w["objects"] == OBJECTS[name], f"{name}: workload changed")
        check(
            m["seconds"] > 0
            and memory["samples"] > 0
            and memory["pss_samples"] > 0
            and memory["pss_mib"] > 0,
            f"{name}: missing samples",
        )
        check(
            m["cpu_s"].keys() == roles and min(m["cpu_s"].values()) >= 0,
            f"{name}: invalid CPU",
        )
        check(
            m["retries"] == 0 and m["job_ms"]["n"] == OBJECTS[name],
            f"{name}: job counts or retries",
        )
        check(
            m["scan_ms"]["n"] == (OBJECTS[name] if name in SCANNED else 0), f"{name}: scan mismatch"
        )
        if name == "idle":
            check(
                90 <= w["seconds"] < 92
                and memory["pss_samples"] >= 89
                and m["empty_queue_checks"] > 0,
                "Short or interrupted idle window",
            )
        if name in ("text", "mixed"):
            check(w["scheduled_seconds"] == 60 and "cpu_60_s" in m, "Missing fixed interval")
            for key, n in (("send", 300), ("delivery", 300), ("list", 60)):
                check(w["text_ms"][key]["n"] == n, f"{name}: incomplete text delivery")
        if name in ("single", "parallel"):
            check(w["ready_ms"]["n"] == 100 and w["ready_ms"]["p95"] > 0, "Incomplete mixed corpus")
            check(w["attach_download_ms"]["n"] == 100, "Incomplete attachment downloads")
        if name == "large":
            check(w["bytes"] == 300 * MIB, "Wrong large file volume")


def common(d):
    return {
        "signatures": d["signatures_sha256"],
        "clamd": d["clamd"],
        "ffmpeg": d["ffmpeg"],
        "inputs_sha256": digest(d["inputs"]),
        "images": {k: v for k, v in d["project"]["images"].items() if k != "media"},
        "bytes": {k: w["bytes"] for k, w in d["windows"].items()},
        "host": d["machine"],
        "vm_disk_kib": d["vm_disk_kib"],
    }


def measures(arm):
    windows = arm["windows"]
    idle = windows["idle"]["metrics"]
    result = {
        "idle_pss_mib": idle["memory"]["pss_mib"],
        "idle_cpu_pct": 100 * idle["cpu_s"]["media"] / idle["seconds"],
        "idle_stack_cpu_pct": 100 * sum(idle["cpu_s"].values()) / idle["seconds"],
        "residual_pss_mib": windows["residual"]["metrics"]["memory"]["pss_mib"],
        "startup_s": arm["startup_s"],
        "control_total_ms": arm["control_total_ms"],
    }
    for name, w in windows.items():
        m = w["metrics"]
        if name in ("idle", "residual"):
            continue
        result[name + "_cpu_s"] = m["cpu_s"]["media"]
        result[name + "_stack_s"] = sum(m["cpu_s"].values())
        result[name + "_peak_rss_mib"] = m["memory"]["peak_rss_mib"]
        if name in ("single", "parallel", "mixed"):
            result[name + "_ready_p95_ms"] = w["ready_ms"]["p95"]
            result[name + "_objects_s"] = w["objects"] / w["seconds"]
        if name in ("large", "burst"):
            result[name + "_mib_s"] = w["bytes"] / MIB / w["seconds"]
            result[name + "_cpu_s_gib"] = 1024 * MIB * m["cpu_s"]["media"] / w["bytes"]
        if name in ("text", "mixed"):
            for key in ("send", "delivery", "list"):
                result[name + "_" + key + "_p95_ms"] = w["text_ms"][key]["p95"]
    return result


def stats(values):
    return {
        key: round(f(values), 4)
        for key, f in (("min", min), ("median", statistics.median), ("max", max))
    }


def pairs(series):
    check(len(series) == len(ORDER), "Six complete pairs required")
    images = {}
    for i, (d, impl) in enumerate(zip(series, ORDER, strict=True)):
        validate(d, impl)
        check(images.setdefault(impl, d["image"]) == d["image"], "Media image changed")
        check(common(d) == common(series[0]), f"Arm {i + 1}: inputs or environment changed")
        if i:
            check(d["started"] > series[i - 1]["started"], "Duplicate or reordered arm")
    return summarize(series, images, common(series[0]))


def summarize(series, images, environment):
    check(images["python"] != images["go"], "Identical worker images")
    values = [measures(d) for d in series]
    by_metric = {}
    for metric in values[0]:
        arms = []
        for i in range(0, len(values), 2):
            a, b = (values[i][metric], values[i + 1][metric])
            if ORDER[i] == "go":
                a, b = b, a
            check(a > 0 and b > 0, "Missing baseline: " + metric)
            arms.append((a, b, 100 * (b - a) / a))
        changes = [r[2] for r in arms]
        higher = metric.endswith(("_objects_s", "_mib_s"))
        by_metric[metric] = {
            "python": stats([row[0] for row in arms]),
            "go": stats([row[1] for row in arms]),
            "delta_pct": stats(changes),
            "ab_pct": stats(changes[::2]),
            "ba_pct": stats(changes[1::2]),
            "pairs_pct": [round(x, 4) for x in changes],
            "wins": sum(x > 0 if higher else x < 0 for x in changes),
        }
        if metric == "idle_pss_mib":
            savings = [r[0] - r[1] for r in arms]
            by_metric[metric]["saving_mib"] = stats(savings)
            by_metric[metric]["pairs_at_least_40_mib"] = sum(s >= 40 for s in savings)
    regressions = []
    for metric in (
        "single_cpu_s",
        "parallel_cpu_s",
        "single_stack_s",
        "parallel_stack_s",
        "single_ready_p95_ms",
        "parallel_ready_p95_ms",
        "large_peak_rss_mib",
        "mixed_send_p95_ms",
        "mixed_delivery_p95_ms",
        "mixed_list_p95_ms",
        "single_objects_s",
        "parallel_objects_s",
    ):
        delta = by_metric[metric]["delta_pct"]["median"]
        if (-delta if metric.endswith("_objects_s") else delta) > 5:
            regressions.append(metric)
    memory = by_metric["idle_pss_mib"]
    return {
        "order": ORDER,
        "images": images,
        "environment": environment,
        "memory_met": memory["saving_mib"]["median"] >= 40 and memory["pairs_at_least_40_mib"] >= 4,
        "cpu_target_met": by_metric["idle_cpu_pct"]["delta_pct"]["median"] <= -25,
        "regressions": regressions,
        "metrics": by_metric,
    }


def compact(arm):
    # No project names, paths, command arguments, uploaded bodies or user data.
    return {
        k: arm[k]
        for k in (
            "started",
            "impl",
            "startup_s",
            "control_ready_ms",
            "control_total_ms",
            "verified",
            "windows",
            "background",
        )
    }


def recalculate(archive):
    # The published compact archive retains only common configuration, input
    # hashes and measured windows. Cleanup is checked on the original reports.
    series, environment = archive["arms"], archive["environment"]
    check(tuple(archive["order"]) == ORDER and len(series) == len(ORDER), "Invalid pair order")
    check(digest(archive["inputs"]) == environment["inputs_sha256"], "Input manifest changed")
    for i, (arm, impl) in enumerate(zip(series, ORDER, strict=True)):
        check(arm["impl"] == impl, "Wrong implementation")
        if i:
            check(arm["started"] > series[i - 1]["started"], "Duplicate or reordered arm")
        validate_windows(arm, set(environment["images"]) | {"media"})
        check(
            {k: w["bytes"] for k, w in arm["windows"].items()} == environment["bytes"],
            "Workload size changed",
        )
    return summarize(series, archive["images"], environment) | {
        "inputs": archive["inputs"],
        "arms": [compact(d) for d in series],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--directory", type=Path, help="12 individual reports")
    source.add_argument("--archive", type=Path, help="Published compact JSON")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.archive:
        summary = recalculate(read(args.archive))
    else:
        series = [read(args.directory / f"{i:02}-{impl}.json") for i, impl in enumerate(ORDER, 1)]
        summary = pairs(series) | {
            "inputs": series[0]["inputs"],
            "arms": [compact(d) for d in series],
        }
    write(args.output, summary)
    print(
        "Memory target",
        summary["memory_met"],
        "idle CPU target",
        summary["cpu_target_met"],
        "regressions",
        summary["regressions"],
    )


if __name__ == "__main__":
    main()

"""Summarize paired Chat Read runs without exporting individual requests."""

import argparse
import json
from pathlib import Path
from statistics import median

from read_metrics import chat_usage

COMMON = (
    "backend_sha256",
    "host",
    "generator",
    "chat_workers",
    "chat_send_concurrency",
    "seconds",
    "modes",
    "cases",
    "messages_per_second",
    "strict",
    "publication",
)
IMPLEMENTATIONS = {"python", "go"}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def window(row):
    audit = row["send_audit"]
    n = row["scheduled"]
    require(
        row["complete"]
        and n > 0
        and row["accepted"] == audit["written"] == audit["confirmed"] == n,
        "Incomplete writes",
    )
    if "reference" in row:
        require(row["reference"]["unchanged"], "Reference application changed")
    require(not row["client"]["retries_skipped"], "Missing retries")
    require(
        not set(row["errors"]) - {"slow_send", "slow_history", "slow_list", "slow_search"},
        "Window has errors beyond latency",
    )
    require(
        row["operations"]["send"] == {"201": n}
        and row["operations"]["retry"] == {"200": row["retries"]},
        "Unexpected write status",
    )
    expected = {"history", "list"} if row["case"] == "combined" else {row["case"]}
    for kind in expected & {"list", "history"}:
        require(row["operations"].get(kind) == {"200": n // row["rate"]}, "Missing reads")
    usage = chat_usage(row)
    drained = row["until_drained"]
    reader = drained["cpu"]["seconds"]["chat-read"]
    metrics = {
        **{
            f"{key}_{p}_ms": value[p]
            for key, value in row["milliseconds"].items()
            if key in ("send", "list", "history", "search", "schedule")
            for p in ("p50", "p95")
        },
        "reader_pss_mib": row["memory"]["chat-read"]["pss_end_mib"],
        "chat_total_pss_mib": usage["pss_end_mib"],
        "reader_cpu_s": reader,
        "reader_cpu_s_per_1000": round(reader * 1000 / n, 3),
        "chat_total_cpu_s_per_1000": usage["cpu_seconds_per_1000_confirmed"]["chat_total"],
        "stack_cpu_s_per_1000": usage["cpu_seconds_per_1000_confirmed"]["stack"],
        "host_busy_pct": row["host"].get("cpu_busy_pct"),
        "postgres_peak": row["postgres_peak"]["chat_total"],
        **({"admission_waited": row["admission"]["waited"]} if "admission" in row else {}),
    }
    return {
        "metrics": metrics,
        "operations": row["operations"],
        "errors": row["errors"],
        "confirmed": n,
        "elapsed_s": row["seconds"],
        "until_drained_s": drained["seconds"],
        "reference": row.get("reference"),
        "host": row["host"],
    }


def summarize(report):
    queues = report["queues"]
    require(
        not queues["outbox"] and queues["lag"] and not any(queues["lag"].values()),
        "Undrained queues",
    )
    require(
        [(r["case"], r["rate"]) for r in report["runs"]]
        == [(case, rate) for case in report["cases"] for rate in report["messages_per_second"]],
        "Missing or out-of-order load window",
    )
    windows = {f"{r['case']}_{r['rate']}": window(r) for r in report["runs"]}
    require(
        len(windows) == len(report["runs"])
        and report["written"]
        == report["accepted"]
        == sum(w["confirmed"] for w in windows.values()),
        "Missing or duplicate windows",
    )
    result = {
        k: report[k]
        for k in (
            "started_utc",
            "finished_utc",
            "chat_read_impl",
            "chat_read_sha256",
            "passed",
            "latency_401_ms",
            "queues",
        )
    }
    if "idle" in report:
        idle = report["idle"]
        result["idle"] = {
            "seconds": idle["seconds"],
            "reader_cpu_pct": round(100 * idle["cpu"]["seconds"]["chat-read"] / idle["seconds"], 3),
            "reader_pss_mib": idle["memory"]["chat-read"]["pss_end_mib"],
            "stack_cpu_pct": round(100 * idle["cpu"]["stack_seconds"] / idle["seconds"], 3),
        }
    result["windows"] = windows
    return result


def compare_runs(reports, *, service, fields, summarize_run):
    impl_key, source_key = service + "_impl", service + "_sha256"
    require(len(reports) >= 2 and len(reports) % 2 == 0, "Pass adjacent Python/Go pairs")
    require(len({r["started_utc"] for r in reports}) == len(reports), "Duplicate run")
    for a, b in zip(reports[::2], reports[1::2], strict=True):
        require(
            {a[impl_key], b[impl_key]} == IMPLEMENTATIONS,
            "Each pair must contain both implementations",
        )
        require(("idle" in a) == ("idle" in b), "Mismatched idle warmup")
        if "idle" in a:
            require(
                abs(a["idle"]["seconds"] - b["idle"]["seconds"]) < 1, "Different idle durations"
            )
    config = {k: reports[0][k] for k in fields}
    for r in reports:
        require(
            r["complete"]
            and r["chat_read"] == "both"
            and not r["diagnostics"]
            and len(r["modes"]) == 1
            and r["cases"]
            and not set(r["cases"]) - {"write", "history", "list", "combined", "private"}
            and all(
                w["mode"] == r["modes"][0] and w["scheduled"] == r["seconds"] * w["rate"]
                for w in r["runs"]
            )
            and r["rounds"] == 1
            and all(r[k] == v for k, v in config.items()),
            "Incompatible runs",
        )
    runs = [summarize_run(r) for r in reports]
    keys = runs[0]["windows"].keys()
    require(bool(keys) and all(r["windows"].keys() == keys for r in runs), "Different load windows")
    medians = {}
    for impl in sorted(IMPLEMENTATIONS):
        group = [r for r in runs if r[impl_key] == impl]
        require(len({r[source_key] for r in group}) == 1, f"{service} source changed")
        medians[impl] = {}
        for key in keys:
            rows = [r["windows"][key] for r in runs]
            require(
                all(w["operations"] == rows[0]["operations"] for w in rows),
                f"Different operation counts or statuses in {key}",
            )
            samples = [r["windows"][key]["metrics"] for r in group]
            require(all(w.keys() == samples[0].keys() for w in samples), "Incomplete metrics")
            medians[impl][key] = {
                k: None if any(w[k] is None for w in samples) else median(w[k] for w in samples)
                for k in samples[0]
            }
    return {"config": config, "medians": medians, "runs": runs}


def compare(reports):
    return compare_runs(reports, service="chat_read", fields=COMMON, summarize_run=summarize)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pairs", type=Path, nargs="+")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    summary = compare([json.loads(path.read_text()) for path in args.pairs])
    args.output.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")

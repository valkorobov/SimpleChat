"""Reconcile storage benchmarks and export only anonymous window statistics."""

import argparse
import json
from collections import Counter
from itertools import pairwise
from pathlib import Path
from statistics import median

import profile_chat
import topology
from compare_chat_read import require
from fixture import GROUPS
from read_metrics import postgres_usage
from run import summary
from storage_totals import elapsed_ms, totals


def occupied(intervals, limit):
    """Union of half-open spans with at least limit active operations."""
    events = Counter()
    for start, end in intervals:
        events[start] += 1
        events[end] -= 1
    count, spans = 0, []
    for at, diff in sorted(events.items()):
        if count < limit <= count + diff:
            begin = at
        if count >= limit > count + diff:
            spans.append((begin, at))
        count += diff
    return spans


def overlap_ms(spans, start, end):
    return round(sum(max(0, min(b, end) - max(a, start)) for a, b in spans) / 1000, 3)


def around(samples, device, start, end):
    """Disk counters bracket the interval. Report their extra time explicitly."""
    previous = [s for s in samples if s["start_us"] <= start]
    after = [s for s in samples if s["start_us"] >= end]
    if not previous or not after:
        return None
    a, b = previous[-1], after[0]
    x, y = a["disk"].get(device), b["disk"].get(device)
    if not x or not y or x["dev"] != y["dev"]:
        return None
    return {
        "extra_ms": [elapsed_ms(start, a["start_us"]), elapsed_ms(b["start_us"], end)],
        **{
            k: y[k] - x[k] if k in y and k in x and y[k] >= x[k] else None
            for k in ("writes", "write_ms", "weighted_ms", "io_ms", "flushes", "flush_ms")
        },
    }


def wait_counts(samples, start, end, name):
    counts = Counter()
    for sample in samples:
        if start <= sample.get("activity_start_us", -1) and sample["activity_end_us"] <= end:
            counts.update(sample[name])
    return dict(counts.most_common())


def wal_initialization(samples, origin, end):
    """Runs of consecutive observations, not measured durations of fsync."""
    events = []
    current = None
    for sample in samples:
        start = sample.get("activity_start_us", -1)
        if not origin <= start <= end:
            continue
        roles = [key.split("/")[0] for key in sample["waits"] if key.endswith("/IO.WalInitSync")]
        if not roles:
            current = None
            continue
        if current is None:
            current = {"first_ms": elapsed_ms(start, origin), "samples": 0, "roles": Counter()}
            events.append(current)
        current["samples"] += 1
        current["roles"].update(roles)
        current["last_ms"] = elapsed_ms(sample["activity_end_us"], origin)
    return events


def request_details(req, samples, device):
    writer = req["chat-write"]
    start, end = writer["admission_start_us"], writer["released_us"]
    concurrent = wait_counts(samples, start, end, "waits")
    disk = around(samples, device, start, end) or {}
    return [
        sum(n for k, n in concurrent.items() if k.endswith("/IO.WalInitSync")),
        sum(n for k, n in concurrent.items() if k.endswith("/LWLock.WALWrite")),
        sum(n for k, n in concurrent.items() if k.endswith("/Lock.object")),
        disk.get("io_ms"),
        disk.get("weighted_ms"),
        disk.get("extra_ms"),
    ]


def observations(row, device):
    storage = row["storage"]
    phases = storage["phases"]
    origin = phases["offer"]
    samples = storage["samples"]
    if "instances" in storage:
        # Match against the Chat cluster only. Disk timing still comes from
        # the single host-wide observation taken just before parallel probes.
        samples = [
            s["instances"][storage["chat_instance"]]
            | {"start_us": s["start_us"], "disk": s["disk"]}
            for s in samples
        ]
    writes = [r for r in row["requests_us"] if r["operation"] in ("send", "retry")]
    slots = []
    commits = []
    for req in writes:
        w = req["chat-write"]
        slots.append((w["admitted_us"], w["released_us"]))
        for i, waits in enumerate(req["commit_waits"]):
            start = w[f"commit_{i}_start_us"]
            end = w[f"commit_{i}_end_us"]
            commits.append((start, end, req, waits))
    full = occupied(slots, 4)
    commit_intervals = [(a, b) for a, b, _, _ in commits]
    all_commit = occupied(commit_intervals, 4)
    long_commit = occupied([(a, b) for a, b in commit_intervals if b - a > 300_000], 1)
    events = []
    categories = {}
    for slow in (False, True):
        group = [(a, b, waits) for a, b, _, waits in commits if (b - a > 300_000) == slow]
        sends = [
            r
            for r in writes
            if r["operation"] == "send" and (r["client"]["total"] > 300_000) == slow
        ]
        writers = [r["chat-write"] for r in sends]
        matched = Counter()
        for _, _, waits in group:
            matched.update(waits)
        categories["slow" if slow else "fast"] = {
            "commits": len(group),
            "sampled": sum(bool(w) for _, _, w in group),
            "waits": matched,
            "sends": len(sends),
            "sends_waiting": sum(w["wait"] > 0 for w in writers),
            "sends_during_wal_init": sum(request_details(r, samples, device)[0] > 0 for r in sends),
            "sends_during_long_commit": sum(
                overlap_ms(long_commit, w["admission_start_us"], w["released_us"]) > 0
                for w in writers
            ),
            "sends_wait_or_commit_over_300_ms": sum(
                w["wait"] + w["commit"] > 300_000 for w in writers
            ),
        }
    for start, end, req, waits in commits:
        if end - start <= 300_000:
            continue
        events.append(
            {
                "op": req["operation"],
                "at_ms": elapsed_ms(start, origin),
                "ms": elapsed_ms(end, start),
                "waits": waits,
                "full_ms": overlap_ms(full, start, end),
                "four_commits_ms": overlap_ms(all_commit, start, end),
                "disk": around(samples, device, start, end),
                "concurrent_waits": wait_counts(samples, start, end, "waits"),
                "chains": wait_counts(samples, start, end, "chains"),
            }
        )
    delayed = []
    for req in writes:
        if req["client"]["total"] <= 300_000:
            continue
        w = req["chat-write"]
        start, admit, end = w["admission_start_us"], w["admitted_us"], w["released_us"]
        delayed.append(
            [
                req["operation"],
                elapsed_ms(start, origin),
                req["client"]["total"] / 1000,
                w["wait"] / 1000,
                overlap_ms(full, start, admit),
                overlap_ms(long_commit, start, admit),
                w["commit"] / 1000,
                w["identity"] / 1000,
                w["pool_acquire"] / 1000,
                w["sql"] / 1000,
                overlap_ms(full, start, end),
                overlap_ms(all_commit, start, end),
                sum(sum(x.values()) for x in req["commit_waits"]),
                *request_details(req, samples, device),
            ]
        )
    # Timestamps of HTTP on a different host are never used to assign a wait.
    return {
        "coverage": storage["coverage"],
        "clock_uncertainty_ms": storage["clock"]["uncertainty_us"] / 1000,
        "clock_drift_ms": storage["clock_drift_us"] / 1000,
        "waits": wait_counts(samples, origin, phases["responses"], "waits"),
        "chains": wait_counts(samples, origin, phases["responses"], "chains"),
        "categories": categories,
        "wal_init_sync": wal_initialization(samples, origin, phases["responses"]),
        "commit_ms": summary([b - a for a, b in commit_intervals], 0.001),
        "wait_ms": summary([w["chat-write"]["wait"] for w in writes], 0.001),
        "full_ms": overlap_ms(full, origin, phases["responses"]),
        "four_commits_ms": overlap_ms(all_commit, origin, phases["responses"]),
        "slow_commits": events,
        "slow_requests": delayed,
    }


def by_phase(storage, device):
    phases = storage["phases"]
    names = ("offer", "responses", "audit", "drain", "drained", "probe_end")
    output = {}
    for start, end in pairwise(names):
        delta = totals(storage, start, end)
        pg = delta["pg"]
        output[start] = {
            "ms": round(delta["seconds"] * 1000, 2),
            "wal_bytes": pg["insert_lsn"],
            "writes_bytes": delta["disk"][device]["write_bytes"],
            "chat_commits": pg["database"]["chat_db"]["xact_commit"],
            "notifications_commits": pg["database"]["notifications_db"]["xact_commit"],
        }
        if "instances" in delta:
            output[start]["wal_bytes_by_instance"] = {
                name: data["insert_lsn"] for name, data in delta["instances"].items()
            }
    clock = storage["clock"]
    origin = phases["offer"]
    output["generator_ms"] = [
        elapsed_ms(clock[k], origin) for k in ("estimated_start_us", "estimated_end_us")
    ]
    return output


def checkpoint_summary(events, origin):
    if events is None:
        return None
    return [{"at_ms": elapsed_ms(e["at_us"], origin), "event": e["event"]} for e in events]


def tail_summary(pg):
    return {
        "wal": pg["wal"],
        "checkpointer": pg["checkpointer"],
        "wal_io": pg["io"]["wal"],
        "wal_init_io": pg["io"].get("wal_init"),
    }


def instance_observations(storage, tail):
    origin, end = storage["phases"]["offer"], storage["phases"]["responses"]
    by_service = {}
    for service, config in storage["instances"].items():
        samples = [s["instances"][service] for s in storage["samples"]]
        by_service[service] = {
            "waits": wait_counts(samples, origin, end, "waits"),
            "chains": wait_counts(samples, origin, end, "chains"),
            "wal_init_sync": wal_initialization(samples, origin, end),
            "checkpoint_events": checkpoint_summary(config["checkpoint_events"], origin),
            "through_tail": tail_summary(tail["instances"][service]),
        }
    return by_service


def window(row, profile, device):
    storage = row["storage"]
    phases = storage["phases"]
    n = row["profile_reads"] if row["case"] == "profile" else row["accepted"]
    d = totals(storage)
    require(row["milliseconds"]["schedule"]["p95"] <= 50, "Generator arrived late")
    require(d["disk"][device]["write_bytes"] is not None, "Missing disk counters")
    settings = storage["settings"]
    chat_pg = d["pg"]
    if "instances" in storage:
        require(not d["reset"], "Counter reset during topology benchmark")
        chat_pg = d["instances"][storage["chat_instance"]]
    require(
        all(settings[k] == "on" for k in ("fsync", "synchronous_commit", "full_page_writes")),
        "Durability mismatch",
    )
    stats = {
        "case": row["case"],
        "round": row["round"],
        "rate": row["rate"],
        "errors": row["errors"],
        "http_ms": row["client"]["milliseconds_by_status"],
        "above_300_ms": row["client"]["above_300_ms"],
        "schedule_p95_ms": row["milliseconds"]["schedule"]["p95"],
        "confirmed": 0 if row["case"] == "profile" else row["send_audit"]["confirmed"],
        "pushes": 0 if row["case"] == "profile" else row["send_audit"]["pushes"],
        "notifications_received": row["drain"]["notifications"] - row["settle"]["notifications"],
        "outbox_at_responses": row["outbox_end"]["pending"],
        "postgres_peak": row["postgres_peak"],
        "session_rpc": row["session_rpc"],
        "clock_uncertainty_ms": storage["clock"]["uncertainty_us"] / 1000,
        "waited": row["admission"]["waited"],
        "admitted": row["admission"]["admitted"],
        "wait_total_ms": row["admission"]["timings_us"]["wait"] / 1000,
        "cpu_s_per_1000": {
            name: round(1000 * point["cpu"]["stack_seconds"] / n, 3)
            for name, point in (
                ("deadline", row["offered"][-1]),
                ("responses", row),
                ("drained", row["until_drained"]),
            )
        },
        "coordinator_cpu_s": row["cpu"]["coordinator_seconds"],
        "safety": row["host"],
        "reference": row["reference"],
        "phases": by_phase(storage, device),
        "segment_offset_bytes": chat_pg["start_bytes"]["insert_lsn"] % settings["segment_bytes"],
        "storage": d,
    }
    if "postgres_limits" in row:
        stats["postgres_usage"] = postgres_usage(row)
    if row["case"] == "profile":
        stats["profile_reads"] = n
    for key in ("notification_tail", "list_failures"):
        if key in row:
            stats[key] = row[key]
    if "coverage" in storage:
        coverage = storage["coverage"]
        require(
            coverage["linux_clock"]
            and not coverage["missing_requests"]
            and not coverage["missing_writes"]
            and not coverage["ring_at_capacity"]
            and coverage["commits"] >= row["admission"]["admitted"],
            "Unmatched write probes",
        )
        stats["probe"] = observations(row, device)
        stats["probe"]["checkpoint_events"] = checkpoint_summary(
            storage["checkpoint_events"], phases["offer"]
        )
        for op in ("send", "list"):
            if op in profile:
                stats["probe"][op] = {
                    key: profile[op][key]
                    for key in ("matched", "at_p95_ms", "at_max_ms", "mean_ms")
                    if key in profile[op]
                }
        # A second view gives lagging counters time to catch up, includes
        # reconciliation and drain, and cannot be charged solely to the clients.
        tail = totals(storage, "offer", "probe_end")
        stats["probe"]["through_tail"] = tail_summary(tail["pg"])
        if "instances" in storage:
            stats["probe"]["instances"] = instance_observations(storage, tail)
    return stats


def topology_metadata(report):
    mode = report.get("storage_topology")
    meta = report["storage_meta"]
    require(
        meta.get("topology") == mode
        and all(("instances" in row["storage"]) == bool(mode) for row in report["runs"]),
        "Unverified PostgreSQL topology",
    )
    if not mode:
        return {}
    expected = topology.instances(mode)
    chat = topology.destination(mode, "chat")
    require(meta["instances"].keys() == expected.keys(), "Unexpected PostgreSQL instances")
    settings = {}
    for row in report["runs"]:
        storage = row["storage"]
        require(
            storage["chat_instance"] == chat
            and storage["instances"].keys() == expected.keys()
            and storage["settings"] == storage["instances"][chat]["settings"],
            "Unexpected Chat instance",
        )
        for service, owners in expected.items():
            spec = storage["instances"][service]
            config = spec["settings"]
            require(
                set(owners) == set(spec["owners"]) == set(meta["instances"][service]["owners"])
                and settings.setdefault(service, config) == config
                and all(
                    config[k] == "on" for k in ("fsync", "synchronous_commit", "full_page_writes")
                ),
                "Inconsistent database owners or settings",
            )
    result = {"storage_topology": mode, "instance_settings": settings, "chat_instance": chat}
    result["storage_settle_seconds"] = report.get("storage_settle_seconds", 0)
    result["warmup_activity"] = report.get("warmup_activity", [])
    result["warmup_http_ms"] = [
        row["client"]["milliseconds_by_status"] for row in report.get("warmup", [])
    ]
    if "checkpoint_wait" in report:
        wait = report["checkpoint_wait"]
        require(
            wait["done"].keys() == expected.keys()
            and all(n >= 0 for n in wait["done"].values())
            and wait["complete"] == all(wait["done"].values()),
            "Inconsistent checkpoint counts",
        )
        result["checkpoint_wait"] = wait
    return result


def check_profile_reads(report):
    queues = report["queues"]
    background = report["profile_background_pair"]
    stopped = report["profile_stopped"]
    require(
        report["passed"]
        and report["strict"]
        and not report["diagnostics"]
        and not report["recover"]
        and report["publication"] == "normal"
        and report["chat_read"] == "both"
        and report["chat_workers"] == 1
        and report["chat_send_concurrency"] == 4
        and report["chat_pool_limits"] == {"chat": 7, "chat-read": 15, "chat-write": 8}
        and report["written"] == report["accepted"] == 0
        and (not background or (report["profile_owner"] == "identity" and report["rounds"] == 1))
        and (not stopped or background)
        and queues["inbox"] == int(background) + int(stopped)
        and not queues["outbox"]
        and set(queues["lag"]) == GROUPS
        and not any(queues["lag"].values())
        and report["messages_per_second"] == [8]
        and report["modes"] == ["v1"]
        and len(report["runs"]) == report["rounds"] > 0,
        "Invalid profile workload or queue drain",
    )
    for i, row in enumerate(report["runs"], 1):
        require(
            row["complete"]
            and row["case"] == "profile"
            and row["round"] == i
            and row["profile_reads"] == row["scheduled"] == report["seconds"] * 8
            and row["rate"] == 8
            and row["accepted"] == row["retries"] == 0
            and row["settle"]["notifications"] == row["drain"]["notifications"] == int(background)
            and not row["errors"]
            and row["reference"]["unchanged"]
            and row["admission"]["admitted"] == row["admission"]["rejected"] == 0
            and row["operations"]
            == {op: {"200": report["seconds"] * 4} for op in ("me", "search")},
            "Incomplete profile read window",
        )


def summarize(report, *, stopped=False):
    if stopped and "warmup_failure" in report and not report["runs"]:
        meta = report["storage_meta"]
        require(
            not report["complete"]
            and not report["passed"]
            and report["generator"] == "ssh"
            and meta["guarded"]
            and meta["cleaned"]
            and meta["reference_unchanged"]
            and report["warmup_failure"]["errors"],
            "Unverified warmup failure",
        )
        return {
            "stand": meta,
            "started_utc": report["started_utc"],
            "finished_utc": report["finished_utc"],
            "storage_topology": report.get("storage_topology"),
            "warmup_failure": report["warmup_failure"],
            "storage_settle_seconds": report.get("storage_settle_seconds", 0),
            "warmup_activity": report.get("warmup_activity", []),
            "complete": False,
            "passed": False,
            "windows": [],
        }
    if stopped:
        # A failed HTTP status stops the series before final Kafka verification.
        # Such a window must never enter a comparison, even if all sends succeeded.
        require(
            not report["complete"]
            and not report["passed"]
            and report["runs"]
            and all(r["complete"] and r["accepted"] for r in report["runs"])
            and report["runs"][-1]["errors"],
            "Expected an interrupted series",
        )
        profiles = [{} for _ in report["runs"]]
    else:
        require(report["complete"] and "queues" in report, "Incomplete benchmark")
        if report["cases"] == ["profile"]:
            check_profile_reads(report)
            profiles = [{} for _ in report["runs"]]
        else:
            profiles = profile_chat.summarize(report)["windows"]
    meta = report["storage_meta"]
    require(
        report["generator"] == "ssh"
        and meta["guarded"]
        and meta["cleaned"]
        and meta["reference_unchanged"],
        "Unverified stand or reference application",
    )
    device = meta["volumes"]["physical"]
    result = {
        **topology_metadata(report),
        "session": report["session"],
        "config": {
            key: report[key]
            for key in (
                "chat_workers",
                "chat_send_concurrency",
                "chat_pool_limits",
                "chat_read",
                "session_workload",
                "session_pool_limits",
                "modes",
                "publication",
                "generator",
                "strict",
            )
        },
        "started_utc": report["started_utc"],
        "finished_utc": report["finished_utc"],
        "seconds": report["seconds"],
        "complete": report["complete"],
        "diagnostics": report["diagnostics"],
        "passed": report["passed"],
        "latency_401_ms": report["latency_401_ms"],
        "queues": report.get("queues"),
        "stand": meta,
        "settings": report["runs"][0]["storage"]["settings"],
        "source": {k: v for k, v in report.items() if k.endswith("_sha256")},
        "windows": [
            window(row, profile, device)
            for row, profile in zip(report["runs"], profiles, strict=True)
        ],
    }
    if report.get("storage_topology") and "idle" in report:
        idle = report["idle"]
        result["idle"] = {
            "seconds": idle["seconds"],
            "host": idle["host"],
            "postgres_usage": postgres_usage(idle),
        }
    if "profile_impl" in report:
        for key in (
            "profile_impl",
            "profile_owner",
            "profile_session_owner",
            "profile_background_pair",
            "profile_stopped",
            "profile_image",
            "profile_recovery",
        ):
            if key in report:
                result[key] = report[key]
    return result


def pair_changes(a, b):
    require(
        a["complete"]
        and b["complete"]
        and not a["diagnostics"]
        and b["diagnostics"]
        and a["config"] == b["config"]
        and a["session"] == b["session"]
        and a.get("storage_topology") == b.get("storage_topology")
        and a["source"] == b["source"]
        and a["stand"]["volumes"] == b["stand"]["volumes"]
        and a["stand"]["binary_sha256"] == b["stand"]["binary_sha256"]
        and len(a["windows"]) == len(b["windows"]) == 1
        and a["seconds"] == b["seconds"],
        "Unmatched profiling pair",
    )
    first, second = a["windows"][0], b["windows"][0]
    require(
        first["case"] == second["case"] and first["rate"] == second["rate"], "Different workload"
    )

    def metrics(x):
        return {
            "send_p95_ms": x["http_ms"]["send 201"]["p95"],
            "cpu_response": x["cpu_s_per_1000"]["responses"],
            "cpu_drained": x["cpu_s_per_1000"]["drained"],
            "coordinator_cpu": x["coordinator_cpu_s"],
            "disk_write": x["storage"]["disk"][a["stand"]["volumes"]["physical"]]["write_bytes"],
        }

    x, y = metrics(first), metrics(second)
    return {k: round((y[k] / v - 1) * 100, 2) if v else None for k, v in x.items()}


def report(files, pairs, background=None, stopped=()):
    results = {}
    rejected = {}
    for path in files:
        require(path.stem not in results, "Duplicate run name")
        results[path.stem] = summarize(json.loads(path.read_text()))
    for path in stopped:
        require(path.stem not in results and path.stem not in rejected, "Duplicate run name")
        rejected[path.stem] = summarize(json.loads(path.read_text()), stopped=True)
    compared = []
    for control, probe in pairs:
        compared.append(
            {
                "control": control,
                "diagnostic": probe,
                "change_pct": pair_changes(results[control], results[probe]),
            }
        )
    stats = {}
    if compared:
        for key in compared[0]["change_pct"]:
            changes = [r["change_pct"][key] for r in compared]
            if None not in changes:
                stats[key] = {
                    "median": round(median(changes), 3),
                    "range": [min(changes), max(changes)],
                }
    return {
        "slow_request_columns": [
            "operation",
            "admission_at_ms",
            "http_ms",
            "queued_ms",
            "queued_while_full_ms",
            "queued_during_long_commit_ms",
            "own_commit_ms",
            "identity_ms",
            "pool_ms",
            "sql_ms",
            "full_during_request_ms",
            "four_commits_during_request_ms",
            "own_commit_samples",
            "concurrent_wal_init_samples",
            "concurrent_wal_write_lock_samples",
            "concurrent_lock_object_samples",
            "device_io_ms",
            "device_weighted_ms",
            "extra_device_ms",
        ],
        "background": totals(json.loads(background.read_text()), "start", "end")
        if background
        else None,
        "pairs": compared,
        "paired_change_pct": stats,
        "stopped": rejected,
        "runs": results,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", type=Path, nargs="+")
    parser.add_argument(
        "--pair", nargs=2, action="append", default=[], metavar=("CONTROL", "PROBE")
    )
    parser.add_argument("--background", type=Path)
    parser.add_argument(
        "--stopped",
        type=Path,
        action="append",
        default=[],
        help="Include a rejected report separately, never in pairs",
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = report(args.reports, args.pair, args.background, args.stopped)
    args.output.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()

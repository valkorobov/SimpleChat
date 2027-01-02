"""Compare independent, balanced PostgreSQL blocks without pooling HTTP percentiles."""

import argparse
import json
from datetime import datetime
from math import ceil
from pathlib import Path
from statistics import median

import profile_storage
import topology
from compare_chat_read import require
from session_metrics import check_routing

LABEL = {"shared": "A", "chat": "B", "chat-notifications": "C"}
ORDERS = ("ABC", "BCA", "CAB", "CBA", "ACB", "BAC")
PAIRS = ("AB", "AC", "BC")
LIMITS = {"send 201": 300, "list 200": 500, "history 200": 500}


def validate_settings(report):
    """Match the actual allocation, not only the requested mode."""
    mode = report["storage_topology"]
    stand = report["stand"]
    images = stand["images"]
    shared = None
    for name, allocation in topology.BUDGETS[mode].items():
        info = stand["instances"][name]
        require(
            tuple(info[k] for k in ("shared_buffers_kib", "wal_buffers_kib", "max_connections"))
            == allocation
            and images[name] == images["db"]
            and info["app_connections"] + info["reserved_connections"] < info["max_connections"],
            "Mismatched budgets or PostgreSQL images",
        )
        pg = report["instance_settings"][name]
        common = {k: v for k, v in pg.items() if k not in ("shared_buffers", "wal_buffers")}
        require(
            (shared is None or shared == common)
            and pg["wal_init_zero"] == pg["wal_recycle"] == pg["autovacuum"] == "on"
            and pg["work_mem"] == "4MB"
            and pg["wal_sync_method"] == "fdatasync"
            and pg["segment_bytes"] == 16 * 1024**2
            and pg["track_io_timing"]
            == pg["track_wal_io_timing"]
            == ("on" if report["diagnostics"] else "off"),
            "Unexpected PostgreSQL settings",
        )
        shared = common
    return shared


def resources(usage, layout, *, diagnostic=False):
    limits = usage["limits"]
    pss = usage["pss"]
    require(limits.keys() == layout.keys(), "Missing PostgreSQL limits")
    for role, limit in limits.items():
        spec = layout[role]
        require(
            limit["capacity"] == spec["max_connections"]
            and limit["reserved"] == spec["reserved_connections"]
            and 0 < limit["client_peak"] < limit["capacity"] - limit["reserved"],
            "No PostgreSQL connection headroom",
        )
    for reading in [pss["postgres"], *(pss["services"][k] for k in limits)]:
        require(not reading["missing"] and reading["samples"] >= 2, "Incomplete PSS samples")
    # Ancillary processes (e.g. Kafka health checks) can exit while reading
    # smaps. Keep the missing count and never impute a diagnostic peak.
    stack = pss["stack"]
    require(
        stack["samples"] >= 2
        and (
            not stack["missing"]
            or (
                diagnostic
                and pss["periodic"]
                and stack["peak_mib"] is None
                and stack["start_mib"] is not None
                and stack["end_mib"] is not None
                and 0 < stack["missing"] <= stack["samples"] - 2
            )
        ),
        "Incomplete stack PSS samples",
    )


def verify(raw, result):
    has_session = result["session"] == "go" or bool(raw.get("session_image"))
    require(
        result["session"] in ("go", "split")
        and raw["session_workload"] == "standard"
        and raw["session_pool_limits"]
        == {"identity": 7 if has_session else 15, "session": 8 if has_session else 0}
        and raw["modes"] == ["v1"]
        and raw["chat_write_impl"] == "go"
        and raw["latency_401_ms"]["n"] == 15
        and len(raw["warmup"]) == raw["rounds"]
        and all(
            r["operations"] == {"history": {"200": 1}, "list": {"200": 1}} and not r["errors"]
            for r in raw["warmup"]
        ),
        "Invalid configuration or warmup",
    )
    layout = result["stand"]["instances"]
    validate_settings(result)
    if "idle" in result:
        require(raw["idle"]["reference"]["unchanged"], "Unverified idle period")
        resources(result["idle"]["postgres_usage"], layout)
    for row, w in zip(raw["runs"], result["windows"], strict=True):
        check_routing(
            result["session"],
            w["session_rpc"],
            row["operations"],
            profile_owner=raw.get("profile_owner"),
            profile_session_owner=raw.get("profile_session_owner"),
        )
        resources(w["postgres_usage"], layout, diagnostic=result["diagnostics"])
        seconds, n = result["seconds"], w["confirmed"]
        if w["case"] == "profile":
            require(
                w["profile_reads"] == 8 * seconds
                and {key: val["n"] for key, val in w["http_ms"].items()}
                == {"me 200": seconds * 4, "search 200": seconds * 4}
                and n == w["admitted"] == w["pushes"] == w["notifications_received"] == 0
                and not w.get("notification_tail")
                and ("profile" in w["postgres_usage"]["pss"]["services"]) != raw["profile_stopped"]
                and (
                    not raw["profile_stopped"]
                    or (
                        raw["profile_owner"] == "identity"
                        and raw["profile_recovery"]["lag"] == 1
                        and raw["profile_recovery"]["recovered_ms"] > 0
                    )
                ),
                "Invalid profile traffic or background process",
            )
            continue
        expected = {"send 201": n, "retry 200": seconds}
        if w["case"] == "combined":
            expected.update(
                {
                    "list 200": seconds,
                    "history 200": seconds,
                    "search 200": 4 * seconds,
                    "denied 404": 2 * ceil(seconds / 5),
                }
            )
        tail = w["notification_tail"]
        require(
            w["case"] in ("combined", "write")
            and {key: val["n"] for key, val in w["http_ms"].items()} == expected
            and w["admitted"] == n + seconds
            and w["pushes"] == w["notifications_received"] == n + 198 * ceil(n / 20)
            and 0 <= tail["pending_first"] <= w["pushes"]
            and tail["polls"] >= 1
            and 0 <= tail["first_ms"] <= tail["upper_ms"]
            and tail["complete_first"] == (tail["polls"] == 1) == (tail["pending_first"] == 0)
            and 0 <= tail["lower_ms"] <= tail["upper_ms"]
            and not w.get("list_failures")
            and (("probe" in w) == result["diagnostics"]),
            "Unexpected workload, fan-out or probes",
        )


def metrics(run):
    (w,) = run["windows"]
    http = w["http_ms"]
    storage = w["storage"]
    device = run["stand"]["volumes"]["physical"]
    usage = w["postgres_usage"]
    return {
        **{
            f"{op.split()[0]}_{p}_ms": data[p]
            for op, data in http.items()
            for p in ("p50", "p95", "p99", "p100")
        },
        "slow_send_pct": 100 * w["above_300_ms"]["send 201"] / w["confirmed"],
        "waited_pct": 100 * w["waited"] / w["admitted"],
        "mean_wait_ms": w["wait_total_ms"] / w["admitted"],
        "cpu_response": usage["cpu_per_1000"]["stack"],
        "cpu_drained": usage["cpu_drained_per_1000"]["stack"],
        "postgres_cpu_drained": usage["cpu_drained_per_1000"]["postgres"],
        "postgres_end_mib": usage["pss"]["postgres"]["end_mib"],
        "stack_end_mib": usage["pss"]["stack"]["end_mib"],
        "disk_write_bytes": storage["disk"][device]["write_bytes"],
        "host_busy_pct": w["safety"]["cpu_busy_pct"],
        "wal_insert_bytes": storage["pg"]["insert_lsn"],
    }


def delta(k, a, b):
    # Percentage points and MiB are absolute changes. All others are relative.
    if k.endswith(("_pct", "_mib")):
        return round(b - a, 4)
    return round(100 * (b - a) / a, 4) if a else None


def tail_benefit(a, b):
    # Even the latest possible completion must beat the earliest baseline.
    if a["complete_first"] or not a["lower_ms"]:
        return None
    return b["upper_ms"] <= 0.8 * a["lower_ms"]


def distribution(values):
    if None in values:
        return None
    return {"median": round(median(values), 4), "range": [min(values), max(values)]}


def block(order, runs):
    require("".join(LABEL[r["storage_topology"]] for r in runs) == order, "Expected order " + order)
    sides = dict(zip(order, runs, strict=True))
    data = {k: metrics(r) for k, r in sides.items()}
    out = {}
    for pair in PAIRS:
        a, b = pair
        change = {k: delta(k, v, data[b][k]) for k, v in data[a].items()}
        tails = [sides[i]["windows"][0]["notification_tail"] for i in pair]
        out[pair] = {"change": change, "tail_20pct_certain": tail_benefit(*tails)}
    return out


def series(case, blocks, runs):
    require(len(blocks) in (3, 6), "Expected three or six complete blocks")
    require(
        len(
            {
                runs[name].get("storage_settle_seconds", 0)
                for block_names in blocks
                for name in block_names
            }
        )
        == 1,
        "Different settling periods",
    )
    changes = []
    wal = {
        k: {"boundaries": 0, "no_boundary": 0, "new_segment": 0, "boundary_without_init": 0}
        for k in "ABC"
    }
    for names, order in zip(blocks, ORDERS[: len(blocks)], strict=True):
        current = [runs[name] for name in names]
        for r in current:
            require(
                r["complete"]
                and r["seconds"] == 60
                and r["session"] == "go"
                and "idle" not in r
                and not r["diagnostics"]
                and len(r["windows"]) == 1,
                "Expected an independent one-minute control",
            )
            w = r["windows"][0]
            require((w["case"], w["rate"], w["round"]) == (case, 10, 1), "Wrong workload")
            key = LABEL[r["storage_topology"]]
            pg = w["storage"]["instances"][r["chat_instance"]]
            init = pg["io"]["wal_init"]["writes"]
            require(init is not None and pg["segment_changes"] is not None, "Missing WAL data")
            crossed = bool(pg["segment_changes"])
            wal[key]["boundaries" if crossed else "no_boundary"] += 1
            wal[key]["new_segment"] += bool(init)
            wal[key]["boundary_without_init"] += crossed and not init
        changes.append({"runs": names, **block(order, current)})
    summary = {}
    for pair in PAIRS:
        summary[pair] = {
            k: distribution([b[pair]["change"][k] for b in changes])
            for k in changes[0][pair]["change"]
        }
    return {"blocks": changes, "paired": summary, "chat_wal_windows": wal}


def comparable(r):
    meta = r["stand"]
    # Locally built manifests can change for every BuildKit invocation. The
    # executable layers, application sources and service binaries must match.
    pinned = {"db", "kafka", "redis", "api", "web"}
    images = {k: v for k, v in meta["images"].items() if k in pinned}
    return (
        r["source"],
        r["config"],
        r["session"],
        images,
        meta["binary_sha256"],
        meta["os"],
        meta["volumes"],
        validate_settings(r),
    )


def compact(r):
    """Keep per-instance evidence. Avoid repeating aggregate counters and raw slow traces."""
    r.pop("settings", None)  # Identical to instance_settings[chat_instance].
    for row in [*r["windows"], r.get("idle", {})]:
        usage = row.get("postgres_usage", {})
        for value in usage.values():
            if "services" in value:
                # The sums are synchronous measurements over all services.
                # Keep the breakdown for PostgreSQL and any missing samples.
                value["services"] = {
                    name: metric
                    for name, metric in value["services"].items()
                    if name in usage["limits"]
                    or (isinstance(metric, dict) and metric.get("missing"))
                }
    for w in r["windows"]:
        storage = w["storage"]
        storage["pg"] = {k: storage["pg"][k] for k in ("insert_lsn", "write_lsn", "flush_lsn")}
        for pg in storage["instances"].values():
            pg.pop("start_bytes")
        w["goals_met"] = {
            op: v["p95"] <= LIMITS[op] for op, v in w["http_ms"].items() if op in LIMITS
        }
        if "probe" in w:
            w["probe"].pop("slow_requests")
    return r


def interrupted(raw):
    """A resource guard may interrupt reconciliation before admission and Kafka checks."""
    if not raw["runs"] or raw["runs"][-1]["complete"]:
        return compact(profile_storage.summarize(raw, stopped=True))
    meta = raw["storage_meta"]
    row = raw["runs"][-1]
    available = row.get("host", {}).get("mem_available_min_bytes")
    require(
        not raw["complete"]
        and not raw["passed"]
        and raw["generator"] == "ssh"
        and meta["guarded"]
        and meta["cleaned"]
        and meta["reference_unchanged"]
        and available is not None
        and available < 512 * 1024**2,
        "Unverified safety interruption",
    )
    return {
        "complete": False,
        "passed": False,
        "reason": "low_available_memory",
        "stand": meta,
        "storage_topology": raw["storage_topology"],
        "started_utc": raw["started_utc"],
        "finished_utc": raw["finished_utc"],
        "safety": row["host"],
        "operations": row.get("operations"),
        "stack_pss": row.get("memory", {}).get("stack_pss", {}).get("stack"),
        "windows": [],
    }


def report(blocks, extra, stopped, background, cost_pair=None):
    names = {case: [[f.stem for f in b] for b in group] for case, group in blocks.items() if group}
    files = [f for group in blocks.values() for b in group for f in b]
    reports, rejected = {}, {}
    standards = {}
    layers = {}
    for path in [*files, *extra, *stopped]:
        require(path.stem not in reports and path.stem not in rejected, "Duplicate run")
        raw = json.loads(path.read_text())
        if path in stopped:
            rejected[path.stem] = interrupted(raw)
            continue
        r = profile_storage.summarize(raw)
        verify(raw, r)
        roots = r["stand"].get("rootfs_sha256", {})
        require(roots and roots.keys() == r["stand"]["images"].keys(), "Missing layer digests")
        for k, v in roots.items():
            require(layers.setdefault(k, v) == v, "Changed executable layers for " + k)
        standard = comparable(r)
        require(
            standards.setdefault((r["session"], r["diagnostics"]), standard) == standard,
            "Non-matching builds, settings or media",
        )
        reports[path.stem] = r
    intervals = sorted((r["started_utc"], r["finished_utc"]) for r in reports.values())
    for (_, finish), (start, _) in zip(intervals, intervals[1:], strict=False):
        require(finish <= start, "Overlapping or reused run")
    for group in names.values():
        end = None
        for b in group:
            for name in b:
                r = reports[name]
                start, finish = (
                    datetime.fromisoformat(r[k]) for k in ("started_utc", "finished_utc")
                )
                require(
                    start < finish and (end is None or end <= start), "Overlapping or reused run"
                )
                end = finish
    cost = {}
    if cost_pair:
        a, b = (reports[name] for name in cost_pair)
        require(
            a.get("storage_settle_seconds") == b.get("storage_settle_seconds")
            and b["checkpoint_wait"]["complete"]
            and len(b["windows"]) == 2,
            "Expected a diagnostic checkpoint pair",
        )
        cost = {
            "runs": cost_pair,
            "first_window_change_pct": profile_storage.pair_changes(
                a, b | {"windows": b["windows"][:1]}
            ),
        }
    return {
        "background": profile_storage.totals(json.loads(background.read_text()), "start", "end")
        if background
        else None,
        "change_units": "AB = B relative to A. *_mib in MiB, *_pct in percentage points, others in percent. CPU seconds per 1000 confirmed.",
        "comparisons": {case: series(case, group, reports) for case, group in names.items()},
        "diagnostic_cost": cost,
        "runs": {k: compact(v) for k, v in reports.items()},
        "stopped": rejected,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for case in ("write", "combined"):
        parser.add_argument("--" + case, type=Path, action="append", nargs=3, default=[])
    parser.add_argument("--extra", type=Path, nargs="+", default=[])
    parser.add_argument("--stopped", type=Path, action="append", default=[])
    parser.add_argument("--background", type=Path)
    parser.add_argument("--cost-pair", nargs=2)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = report(
        {"write": args.write, "combined": args.combined},
        args.extra,
        args.stopped,
        args.background,
        args.cost_pair,
    )
    args.output.write_text(json.dumps(result, allow_nan=False, indent=2) + "\n")


if __name__ == "__main__":
    main()

"""Compare Go Profile and direct Identity routes or archived three-way experiments."""

import argparse
import json
import re
from collections import Counter, defaultdict
from datetime import datetime
from itertools import pairwise
from math import isfinite
from pathlib import Path
from statistics import median

import compare_inbox
import compare_topology
import list_probe
import profile_storage
from compare_chat_read import require

ARCHIVE_SIDE = {"python": "A", "go": "B", "identity": "C"}
EXPECTED = {"read": 6, "mixed": 6, "fast": 3, "control": 3}
GROUP = ("profile", "identity", "session")


def side(row):
    # Old reports encoded direct Identity as a separate implementation.
    if row.get("profile_owner") == "identity":
        return "C"
    return ARCHIVE_SIDE.get(row.get("profile_impl"))


def fingerprint(raw, result):
    """Apply the existing checks for all fixed services, isolating the variable one."""
    meta = result["stand"]
    binaries = meta["binary_sha256"]
    layers = meta["rootfs_sha256"]
    images = meta["images"]
    source = result["source"]
    go = raw["profile_impl"] == "go"
    require(
        raw["inbox_impl"] == raw["notifications_impl"] == raw["chat_read_impl"] == "go"
        and raw["profile_image"] == images["profile"]
        and (images["profile"] != images["identity"]) == go
        and (layers["profile"] != layers["identity"]) == go
        and ("profile" in binaries) == ("profile_sha256" in source) == go,
        "Unexpected Profile implementation or peer configuration",
    )
    candidate = (layers["profile"],)
    if go:
        candidate += (source["profile_sha256"], binaries["profile"])
    require(
        all(re.fullmatch("[0-9a-f]{64}", digest) for digest in candidate),
        "Bad Profile digest",
    )
    peers = result | {
        "stand": meta | {"binary_sha256": {k: v for k, v in binaries.items() if k != "profile"}}
    }
    return compare_inbox.fingerprint(raw, peers, "profile"), candidate


def validate(raw, *, extra=False):
    impl, resolver = raw["profile_impl"], raw["profile_session_owner"]
    direct = raw["profile_owner"] == "identity"
    require(
        raw["profile_owner"] in ("identity", "profile")
        and impl in (("identity", "go") if direct else ("python", "go"))
        and (resolver == "local" if direct else resolver in ("session", "identity"))
        and raw["session"] == "go"
        and raw["strict"]
        and not raw["diagnostics"]
        and raw["rounds"] == 1
        and raw["storage_topology"] == "shared"
        and raw["cases"] in (["profile"], ["combined"])
        and (
            extra
            or (
                raw["seconds"] == 60
                and raw["storage_settle_seconds"] == 30
                and raw.get("profile_post_warmup_seconds") == 30
                and len(raw["runs"]) == 1
                and "idle" in raw
                and 90 <= raw["idle"]["seconds"] < 91
            )
        ),
        "Unexpected route, workload, or idle window",
    )
    result = profile_storage.summarize(raw)
    compare_topology.verify(raw, result)
    if raw.get("profile_background_pair"):
        require(
            raw.get("profile_directory_rows_after_drain") == 1000,
            "Missing full directory verification after drain",
        )
    require(
        [w["rate"] for w in result["windows"]] == raw["messages_per_second"]
        and raw["passed"] == all(not w["errors"] for w in result["windows"]),
        "Unexpected rate or benchmark status",
    )
    for row, w in zip(raw["runs"], result["windows"], strict=True):
        require(
            not w["session_rpc"]["updated"]
            and row["operations"]
            == {k.split()[0]: {k.split()[1]: v["n"]} for k, v in w["http_ms"].items()},
            "Activity or unexpected HTTP responses during the comparison",
        )
        observed = {k: v for k, v in row.get("milliseconds", {}).items() if k.endswith("_rpc")}
        expected = {
            f"{op}_{kind}_rpc": row["operations"][op]["200"]
            for op in ("me", "search")
            if op in row["operations"] and not direct
            for kind in ("resolve", "lookup")
        }
        if not extra or observed:
            require(
                {k: v["n"] for k, v in observed.items()} == expected
                and all(
                    0 <= v["p50"] <= v["p95"] <= v["p99"] <= v["p100"] < float("inf")
                    for v in observed.values()
                ),
                "Missing or unexpected per-method RPC timings",
            )
        w["profile_rpc_ms"] = observed
        w["method_schedule_ms"] = {}
        for op in ("me", "search"):
            if op not in row["operations"]:
                continue
            timing = row.get("milliseconds", {}).get(op + "_schedule")
            if extra and timing is None:
                continue
            require(
                timing and timing["n"] == raw["seconds"] * 4 and 0 <= timing["p95"] <= 50,
                "Missing or late scheduled Profile requests",
            )
            w["method_schedule_ms"][op] = timing
        if w["case"] == "combined":
            n = w["rate"] * raw["seconds"]
            require(
                w["rate"] in (5, 10)
                and w["confirmed"] == n
                and row["send_audit"]["by_status"] == {"201 confirmed": n},
                "Incomplete send confirmations",
            )
    return result


def usage(row, stopped, *, idle=False):
    """Preserve measured simultaneous group peaks, never sum individual maxima."""
    data = row["postgres_usage"]
    pss = data["pss"]
    roles = tuple(r for r in GROUP if not (stopped and r == "profile"))
    require(
        set(roles) <= pss["services"].keys() and ("profile" in pss["services"]) != stopped,
        "Wrong Profile processes in PSS samples",
    )
    memory = pss["services"] | {k: pss[k] for k in ("stack", "postgres", "profile_group")}

    def cpu(key):
        point = data[key]
        services = point["services"]
        require(services.keys() == pss["services"].keys(), "Different CPU and PSS services")
        return services | {
            "stack": point["stack"],
            "postgres": point["postgres"],
            "profile_group": round(sum(services[r] for r in roles), 6),
        }

    if idle:
        first = {k: round(100 * v / row["seconds"], 6) for k, v in cpu("cpu_s").items()}
    else:
        first, last = cpu("cpu_per_1000"), cpu("cpu_drained_per_1000")
    metrics, components = {}, {}
    for role, reading in memory.items():
        require(
            not reading["missing"]
            and reading["samples"] >= 2
            and 0 < max(reading["start_mib"], reading["end_mib"]) <= reading["peak_mib"]
            and first[role] >= 0
            and (idle or first[role] <= last[role]),
            f"Incomplete CPU or PSS for {role}",
        )
        values = {k: reading[k] for k in ("end_mib", "peak_mib")}
        if idle:
            values["cpu_pct"] = first[role]
        else:
            values.update(response_cpu=first[role], drained_cpu=last[role])
        if role in (*roles, "profile_group", "stack", "postgres"):
            prefix = ("idle_" if idle else "") + role
            metrics.update({prefix + "_" + k: v for k, v in values.items()})
        else:
            components[role] = values
    return metrics, components


def window(w, device, stopped):
    http = w["http_ms"]
    goals = {
        op.split()[0]: http[op]["p95"] <= limit
        for op, limit in compare_topology.LIMITS.items()
        if op in http
    }
    require(
        w["errors"] == {"slow_" + op: 1 for op, met in goals.items() if not met},
        "Non-latency errors or inconsistent goals",
    )
    storage = w["storage"]
    pg = storage["instances"]["db"]
    disk = storage["disk"][device]
    metrics, other = usage(w, stopped)
    metrics.update(
        {
            f"{op.split()[0]}_{p}_ms": data[p]
            for op, data in http.items()
            for p in ("p50", "p95", "p99", "p100")
        }
    )
    metrics.update(
        disk_write_bytes=disk["write_bytes"],
        wal_bytes=pg["insert_lsn"],
        host_busy_pct=w["safety"]["cpu_busy_pct"],
    )
    require(
        all(type(v) in (float, int) and isfinite(v) and v >= 0 for v in metrics.values()),
        "Invalid window measurement",
    )
    return {
        "case": w["case"],
        "rate": w["rate"],
        "metrics": metrics,
        "other_services": other,
        "goals_met": goals,
        "responses": {k: v["n"] for k, v in http.items()},
        "confirmed": w["confirmed"],
        "notifications": w["notifications_received"],
        "schedule_p95_ms": w["schedule_p95_ms"],
        "rpc": w["session_rpc"],
        "profile_rpc_ms": w["profile_rpc_ms"],
        "method_schedule_ms": w["method_schedule_ms"],
        "reference": w.get("reference"),
        "pss_samples": w["postgres_usage"]["pss"]["stack"]["samples"],
        "client_peak": w["postgres_usage"]["limits"]["db"]["client_peak"],
        "commits": {k: v["xact_commit"] for k, v in pg["database"].items()},
        "wal_init_writes": pg["io"]["wal_init"]["writes"],
        "wal_boundary": bool(pg["segment_changes"]) if pg["segment_changes"] is not None else None,
        "disk": {k: disk.get(k) for k in ("read_bytes", "io_ms", "weighted_ms")},
        "iowait_pct": storage["host"]["iowait_pct"],
        "host": w["safety"],
    }


def compact(r):
    stopped = r.get("profile_stopped", False)
    device = r["stand"]["volumes"]["physical"]
    run = {
        "side": side(r),
        "owner": r["profile_owner"],
        "resolver": r["profile_session_owner"],
        "stopped": stopped,
        "background_pair": r.get("profile_background_pair", False),
        "seconds": r["seconds"],
        "passed": r["passed"],
        "started_utc": r["started_utc"],
        "finished_utc": r["finished_utc"],
        "unauthorized_ms": r.get("latency_401_ms"),
        "queues": r.get("queues"),
        "guard": {
            k: r["stand"][k]
            for k in ("guarded", "cleaned", "reference_unchanged")
            if k in r["stand"]
        },
        "windows": [window(w, device, stopped) for w in r["windows"]],
    }
    if "idle" in r:
        idle = r["idle"]
        metrics, other = usage(idle, stopped, idle=True)
        run["idle"] = {
            "seconds": idle["seconds"],
            "metrics": metrics,
            "other_services": other,
            "host": idle["host"],
        }
    if stopped:
        run["recovery"] = {k: r["profile_recovery"][k] for k in ("lag", "recovered_ms")}
    return run


def interrupted(raw):
    """Only keep counters. Startup failures may precede the stack and all probes."""
    meta = raw.get("storage_meta", {})
    stage = "measurement" if raw["runs"] else "warmup" if "warmup_failure" in raw else "setup"
    missing = {}
    if raw["complete"]:
        # A validation failure can stop the series after successful HTTP and teardown.
        for index, row in enumerate([raw.get("idle", {}), *raw["runs"]]):
            services = row.get("memory", {}).get("stack_pss", {}).get("services", {})
            failed = {k: v["missing"] for k, v in services.items() if v["missing"]}
            if failed:
                missing["idle" if not index else f"window{index}"] = failed
        require(
            missing and meta.get("cleaned") and meta.get("reference_unchanged"),
            "Complete run marked as interrupted",
        )
        stage = "pss"
    else:
        require(not raw["passed"], "Passed run marked as interrupted")
    return {
        "side": side(raw),
        "stage": stage,
        "missing_pss_samples": missing,
        "exception": raw.get("exception_type"),
        "cleaned": meta.get("cleaned"),
        "reference_unchanged": meta.get("reference_unchanged"),
        "windows": [interrupted_window(w) for w in raw["runs"]],
    }


def interrupted_window(w):
    result = {
        k: w[k]
        for k in ("case", "rate", "complete", "accepted", "operations", "errors", "host")
        if k in w
    }
    for failure in w.get("list_failures", []):
        # Apply the same whitelist as the load client. Drop arbitrary exception strings.
        probe = list_probe.decode(list_probe.failure_header(failure.get("attempts", [])))
        if failure.get("source") != "inbox":
            probe = {"source": "client" if failure.get("source") == "client" else "unknown"}
        for k in ("status", "http_ms"):
            if type(failure.get(k)) in (int, float):
                probe[k] = failure[k]
        result.setdefault("list_failures", []).append(probe)
    return result


def delta(a, b):
    return {k: compare_topology.delta(k, value, b[k]) for k, value in a.items() if k in b}


def summarize(rows, *, changes=False):
    result = {}
    for key in rows[0]:
        values = [row[key] for row in rows]
        if changes:
            summary = compare_topology.distribution(values)
            if summary:
                summary["decreased"] = sum(v < 0 for v in values)
            result[key] = summary
        else:
            result[key] = round(median(values), 6)
    return result


def aggregate(name, blocks, runs):
    expected = EXPECTED.get(name, 3)
    orders = []
    metrics = defaultdict(list)
    pairs = defaultdict(list)
    for block in blocks:
        sides = block["runs"]
        order = block["order"]
        orders.append(order)
        data = {}
        for side, run in sides.items():
            r = runs[run]
            data[side] = r["idle"]["metrics"] | r["windows"][0]["metrics"]
            metrics[side].append(data[side])
        comparisons = compare_topology.PAIRS if "A" in sides else ("BC",)
        for pair in ("CP",) if name == "background" else comparisons:
            change = delta(data[pair[0]], data[pair[1]])
            block[pair] = change
            pairs[pair].append(change)
    if name == "background":
        complete = len(orders) == 3 and set(orders) == {"CP", "PC"}
    else:
        wanted = 6 if len(orders) > 3 else expected
        if orders and len(orders[0]) == 2:
            complete = len(orders) == wanted and abs(orders.count("BC") - orders.count("CB")) <= 1
        else:
            complete = Counter(orders) == Counter(compare_topology.ORDERS[:wanted])
    out = {
        "complete": complete,
        "minimum_blocks": expected,
        "orders": orders,
        "blocks": blocks,
        "medians": {side: summarize(rows) for side, rows in metrics.items()},
        "paired": {pair: summarize(rows, changes=True) for pair, rows in pairs.items()},
    }
    if name == "background" and blocks:
        out["recovery_ms"] = compare_topology.distribution(
            [runs[block["runs"]["P"]]["recovery"]["recovered_ms"] for block in blocks]
        )
    return out


def report(blocks=(), background=(), extra=(), stopped=(), *, route_pairs=()):
    require(not (blocks and route_pairs), "Cannot mix archived blocks and route pairs")
    runs, rejected, builds = {}, {}, {}
    starts, intervals = {}, []
    standards = {}

    def load(path, *, scout=False):
        path = Path(path)
        key = path.stem
        require(key not in runs and key not in rejected, "Duplicate run name")
        raw = json.loads(path.read_text())
        r = validate(raw, extra=scout)
        standard, candidate = fingerprint(raw, r)
        if not scout:
            # The workload rate may differ between series, but no other peer settings.
            others = standard[:1] + standard[2:]
            require(
                standards.setdefault("peers", others) == others,
                "Different peer builds or settings",
            )
            impl = "go" if r["profile_impl"] == "go" else "python"
            if r["profile_owner"] == "identity":
                require(
                    standards.setdefault("direct", impl) == impl,
                    "Changed background Profile implementation",
                )
            require(
                standards.setdefault(impl, candidate) == candidate,
                "Changed Profile build",
            )
        start, end = (datetime.fromisoformat(r[k]) for k in ("started_utc", "finished_utc"))
        require(start.tzinfo and end.tzinfo and start < end, "Invalid run timestamps")
        starts[key] = start
        intervals.append((start, end))
        runs[key] = compact(r)
        if raw.get("profile_background_pair"):
            runs[key]["profile_directory_rows_after_drain"] = raw[
                "profile_directory_rows_after_drain"
            ]
        build = {
            "source": r["source"],
            "binaries": r["stand"]["binary_sha256"],
            "layers": r["stand"]["rootfs_sha256"],
            "postgresql": r.get("instance_settings", {}).get("db", {}),
            "config": r["config"],
            "host": {
                k: r["stand"][k]
                for k in ("os", "distribution", "cpu_count", "postgres_version")
                if k in r["stand"]
            },
        }
        build_id = next((k for k, v in builds.items() if v == build), str(len(builds) + 1))
        builds[build_id] = build
        runs[key]["build"] = build_id
        return key

    groups = defaultdict(list)
    expected = "BC" if route_pairs else "ABC"
    for label, *files in route_pairs or blocks:
        names = sorted((load(path) for path in files), key=starts.get)
        sides = {runs[k]["side"]: k for k in names}
        require(
            len(names) == len(expected)
            and set(sides) == set(expected)
            and not any(runs[k]["stopped"] or runs[k]["background_pair"] for k in names),
            f"Each block requires {expected} with a running Profile outside a background pair",
        )
        require(
            standards["direct"] == ("go" if route_pairs else "python"),
            "Wrong background Profile implementation for this comparison",
        )
        resolver = runs[sides["B"]]["resolver"]
        if "A" in sides:
            require(runs[sides["A"]]["resolver"] == resolver, "Mixed Profile session owners")
        cases = {(runs[k]["windows"][0]["case"], runs[k]["windows"][0]["rate"]) for k in names}
        require(len(cases) == 1, "Mismatched workload within a block")
        case, rate = cases.pop()
        if case == "profile":
            group = "read" if resolver == "session" else "control"
        else:
            require(resolver == "session", "Unexpected resolver in combined test")
            group = "mixed" if rate == 5 else "fast"
        groups[group].append({"label": label, "order": "".join(sides), "runs": sides})
    for active, paused in background:
        c, p = load(active), load(paused)
        require(
            all(
                runs[k]["side"] == "C"
                and runs[k]["windows"][0]["case"] == "profile"
                and runs[k]["background_pair"]
                for k in (c, p)
            )
            and not runs[c]["stopped"]
            and runs[p]["stopped"],
            "Expected matching background warmup for direct Identity with Profile on and off",
        )
        groups["background"].append(
            {"order": "CP" if starts[c] < starts[p] else "PC", "runs": {"C": c, "P": p}}
        )
    scouts = [load(path, scout=True) for path in extra]
    for path in stopped:
        require(path.stem not in runs and path.stem not in rejected, "Duplicate run name")
        raw = json.loads(path.read_text())
        rejected[path.stem] = interrupted(raw)
        if raw.get("started_utc"):
            start = datetime.fromisoformat(raw["started_utc"])
            require(start.tzinfo, "Invalid interrupted run timestamp")
            starts[path.stem] = start
    require(runs or rejected, "Missing input")
    for (_, end), (start, _) in pairwise(sorted(intervals)):
        require(end <= start, "Overlapping or reused windows")
    # Pair only consecutive runs, accounting for other scenarios, scouts
    # and interrupted attempts even when CLI arguments arrive out of order.
    positions = {key: i for i, key in enumerate(sorted(starts, key=starts.get))}
    comparisons = {}
    for name in (*EXPECTED, "background"):
        ordered = sorted(groups[name], key=lambda b: min(starts[k] for k in b["runs"].values()))
        for block in ordered:
            indices = [positions[k] for k in block["runs"].values()]
            require(
                max(indices) - min(indices) + 1 == len(indices),
                "Interleaved Profile block",
            )
        comparisons[name] = aggregate(name, ordered, runs)
    comparison = (
        "BC = direct Identity relative to Go Profile." if route_pairs else "AB = B relative to A."
    )
    return {
        "units": f"{comparison} CP = paused vs running Profile in C. *_mib in MiB, *_pct in percentage points, other changes in percent. CPU seconds per 1000 profile GETs or confirmed sends. PSS peak is the highest synchronous sample.",
        "main_complete": all(comparisons[k]["complete"] for k in ("read", "mixed")),
        "groups": comparisons,
        "runs": runs,
        "builds": builds,
        "extra": scouts,
        "stopped": rejected,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--route-pair",
        action="append",
        nargs=3,
        default=[],
        metavar=("NAME", "B", "C"),
        help="Go Profile and direct Identity with Go Profile running in the background",
    )
    parser.add_argument(
        "--block",
        action="append",
        nargs=4,
        default=[],
        metavar=("NAME", "A", "B", "C"),
        help="Read archived three-way experiments",
    )
    parser.add_argument("--background-pair", action="append", nargs=2, type=Path, default=[])
    parser.add_argument("--extra", action="append", type=Path, default=[])
    parser.add_argument("--stopped", action="append", type=Path, default=[])
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = report(
        args.block, args.background_pair, args.extra, args.stopped, route_pairs=args.route_pair
    )
    args.output.write_text(json.dumps(result, allow_nan=False, indent=2) + "\n")


if __name__ == "__main__":
    main()

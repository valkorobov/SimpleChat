"""Compare archived Inbox or Notifications pairs from a guarded Raspberry Pi stand."""

import argparse
import json
import re
from collections import defaultdict
from datetime import datetime
from itertools import pairwise
from math import isfinite
from pathlib import Path
from statistics import median

import compare_topology
import profile_storage
from compare_chat_read import require

SIDES = ("python", "go")


def fingerprint(raw, result, service):
    """Match executable layers even when BuildKit produces a new image manifest."""
    stand = result["stand"]
    images = stand["images"]
    layers = stand["rootfs_sha256"]
    binaries = stand["binary_sha256"]
    source = result["source"]
    session = result["session"] == "go" or bool(raw.get("session_image"))
    roles = {"chat-write", "chat-read", "file-delivery"}
    if session:
        roles.add("session")
    # Pre-migration archives used the same backend image for both processes.
    if "realtime" in images and images["realtime"] != images["identity"]:
        roles.add("realtime")
    for name in ("inbox", "notifications", "profile", "presence", "media"):
        if name in ("profile", "presence", "media"):
            # The Profile comparison validates its own candidate. Older
            # archives can predate the separate Profile, Presence and Media binaries.
            if service == name:
                continue
            if name + "_impl" not in raw:
                require(
                    name + "_image" not in raw
                    and name + "_sha256" not in source
                    and images.get(name, images["identity"]) == images["identity"]
                    and layers.get(name, layers["identity"]) == layers["identity"],
                    f"Missing {name.title()} implementation",
                )
                continue
            require(raw[name + "_impl"] == "go", f"Unexpected {name.title()} implementation")
        # Older Inbox measurements predate the Go Notifications build.
        if name == "notifications" and "notifications_impl" not in raw and service == "inbox":
            continue
        impl = raw.get(name + "_impl")
        go = impl == "go"
        if go:
            roles.add(name)
        require(
            impl in SIDES
            and raw.get(name + "_image") == images.get(name)
            and name in images
            and (images[name] != images["identity"]) == go
            and (layers[name] != layers["identity"]) == go
            and bool(source.get(name + "_sha256")) == go,
            f"Inconsistent {name} implementation",
        )
    require(
        layers.keys() == images.keys()
        and binaries.keys() == roles
        and roles <= images.keys()
        and ("session" in images) == session
        and all(
            raw[role.replace("-", "_") + "_image"] == images.get(role)
            for role in ("identity", "chat-write", "session")
        )
        and bool(source["session_sha256"]) == session
        and source["session_binary_sha256"] == binaries.get("session"),
        "Inconsistent peer implementation",
    )
    hashes = [
        source["backend_sha256"],
        source["chat_read_sha256"],
        source["chat_write_sha256"],
        *layers.values(),
        *binaries.values(),
        *(value for value in source.values() if value is not None),
    ]
    require(
        all(isinstance(v, str) and re.fullmatch("[a-f0-9]{64}", v) for v in hashes),
        "Invalid build digest",
    )
    common = result | {
        "source": {k: v for k, v in source.items() if k != service + "_sha256"},
        "stand": stand | {"binary_sha256": {k: v for k, v in binaries.items() if k != service}},
    }
    return (
        compare_topology.comparable(common),
        raw["messages_per_second"],
        {k: v for k, v in layers.items() if k != service},
        raw["host"],
        stand["cpu_count"],
        stand["instances"],
        result["instance_settings"],
    )


def resources(row, metrics, service, *, idle=False):
    usage = row["postgres_usage"]
    pss = usage["pss"]
    memory = pss["services"][service]
    require(memory["samples"] >= 2 and not memory["missing"], f"Incomplete {service} PSS")

    def cpu(key, role):
        counters = usage[key]
        return counters["stack"] if role == "stack" else counters["services"][role]

    for role, reading in ((service, memory), ("stack", pss["stack"])):
        require(
            all(reading[k] is not None and reading[k] > 0 for k in ("start_mib", "end_mib")),
            "Missing PSS",
        )
        prefix = ("idle_" if idle else "") + role
        metrics[prefix + "_end_mib"] = reading["end_mib"]

        if idle:
            metrics[prefix + "_cpu_pct"] = round(100 * cpu("cpu_s", role) / row["seconds"], 6)
        else:
            response = cpu("cpu_per_1000", role)
            drained = cpu("cpu_drained_per_1000", role)
            require(0 <= response <= drained, "CPU counters decreased during drain")
            metrics[prefix + "_response_cpu_s_per_1000"] = response
            metrics[prefix + "_drained_cpu_s_per_1000"] = drained


def window(result, service):
    (w,) = result["windows"]
    http = w["http_ms"]
    goals = {
        op.split()[0]: http[op]["p95"] <= limit for op, limit in compare_topology.LIMITS.items()
    }
    require(
        w["errors"] == {"slow_" + op: 1 for op, met in goals.items() if not met}
        and result["passed"] == all(goals.values()),
        "Inconsistent latency goals or non-latency errors",
    )
    metrics = {
        "list_" + key + "_ms": http["list 200"]["p100" if key == "max" else key]
        for key in ("p50", "p95", "p99", "max")
    }
    metrics["send_p95_ms"] = http["send 201"]["p95"]
    metrics["history_p95_ms"] = http["history 200"]["p95"]
    resources(w, metrics, service)
    if "idle" in result:
        require(90 <= result["idle"]["seconds"] < 91, "Expected 90 seconds of idle")
        resources(result["idle"], metrics, service, idle=True)
    require(
        all(type(v) in (float, int) and isfinite(v) and v >= 0 for v in metrics.values()),
        f"Invalid {service} measurement",
    )
    pg = w["storage"]["instances"]["db"]
    init = pg["io"]["wal_init"]["writes"]
    require(
        type(init) is int and init >= 0 and pg["segment_changes"] is not None, "Missing WAL data"
    )
    return {
        "metrics": metrics,
        "goals_met": goals,
        "correctness": {
            "confirmed": w["confirmed"],
            "lists": http["list 200"]["n"],
            "notifications": w["notifications_received"],
            "queues_drained": True,
        },
        "wal_init_writes": init,
        "wal_boundary": bool(pg["segment_changes"]),
    }


def validate(raw, impl, service):
    allowed_rates = ([5], [10]) if service == "notifications" else ([10],)
    require(
        raw.get(service + "_impl") == impl
        and raw.get("storage_topology") == "shared"
        and raw.get("storage_settle_seconds") == 30
        and raw["strict"]
        and not raw["diagnostics"]
        and raw["rounds"] == 1
        and raw["seconds"] == 60
        and raw["messages_per_second"] in allowed_rates
        and raw["cases"] == ["combined"]
        and raw["modes"] == ["v1"]
        and raw["chat_read_impl"] == "go"
        and len(raw["runs"]) == 1,
        "Expected a strict, shared, 60s v1 combined window at a supported rate for " + impl,
    )
    result = profile_storage.summarize(raw)
    compare_topology.verify(raw, result)
    w = result["windows"][0]
    rate = raw["messages_per_second"][0]
    sent = raw["seconds"] * rate
    require(
        w["rate"] == rate
        and w["confirmed"] == sent
        and not w["session_rpc"]["updated"]
        and raw["runs"][0]["send_audit"]["by_status"] == {"201 confirmed": sent}
        and raw["runs"][0]["operations"]
        == {k.split()[0]: {k.split()[1]: v["n"]} for k, v in w["http_ms"].items()},
        "Incomplete confirmations or unexpected traffic",
    )
    return result


def medians(pairs):
    # Aggregate window percentiles and paired changes separately. Only pairs
    # with an idle measurement contribute to the corresponding idle metrics.
    output = {}
    for key in (*SIDES, "change"):
        rows = [p[key] if key == "change" else p[key]["metrics"] for p in pairs]
        grouped = defaultdict(list)
        for row in rows:
            for name, value in row.items():
                grouped[name].append(value)
        output[key] = {
            k: None if None in values else round(median(values), 6) for k, values in grouped.items()
        }
    return output


def compare(pairs, service="inbox"):
    standards, groups, intervals = {}, defaultdict(list), []
    for pair in pairs:
        rows, starts = {}, {}
        session = None
        for impl, raw in zip(SIDES, pair, strict=True):
            r = validate(raw, impl, service)
            require(session in (None, r["session"]), "Mixed Session modes in a pair")
            session = r["session"]
            standard = fingerprint(raw, r, service)
            require(
                standards.setdefault(session, standard) == standard, "Unmatched builds or settings"
            )
            if impl == "go":
                build = (
                    r["source"][service + "_sha256"],
                    r["stand"]["binary_sha256"][service],
                    r["stand"]["rootfs_sha256"][service],
                )
                require(
                    standards.setdefault("candidate", build) == build, f"Changed Go {service} build"
                )
            start, end = (datetime.fromisoformat(r[k]) for k in ("started_utc", "finished_utc"))
            require(start.tzinfo and end.tzinfo and start < end, "Invalid run timestamps")
            starts[impl] = start
            intervals.append((start, end))
            rows[impl] = window(r, service)
        a, b = (rows[k]["metrics"] for k in SIDES)
        require(a.keys() == b.keys(), "Mismatched idle warmup")
        rows["order"] = sorted(SIDES, key=starts.get)
        rows["change"] = {k: compare_topology.delta(k, v, b[k]) for k, v in a.items()}
        groups[session].append((min(starts.values()), rows))
    require(groups, f"Missing {service} pairs")
    for (_, end), (start, _) in pairwise(sorted(intervals)):
        require(end <= start, "Overlapping or reused benchmark run")
    output = {}
    for session, group in groups.items():
        ordered = [row for _, row in sorted(group)]
        output[session] = {
            "pairs": ordered,
            "idle_pairs": sum(f"idle_{service}_cpu_pct" in p["change"] for p in ordered),
            "medians": medians(ordered),
        }
    return {
        "change_units": "Go relative to Python. *_mib in MiB, *_pct in percentage points, others in percent. CPU seconds per 1000 confirmed sends.",
        "groups": output,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--pair", nargs=2, metavar=("PYTHON", "GO"), action="append", type=Path, required=True
    )
    parser.add_argument("--service", choices=("inbox", "notifications"), default="inbox")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    pairs = ([json.loads(path.read_text()) for path in pair] for pair in args.pair)
    args.output.write_text(
        json.dumps(compare(pairs, args.service), allow_nan=False, indent=2) + "\n"
    )


if __name__ == "__main__":
    main()

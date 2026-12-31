"""Join disposable load observations on the Pi before discarding process IDs."""

import platform
from collections import Counter, defaultdict
from contextlib import asynccontextmanager

import remote_load
from storage_probe import Probe


def chain(row, processes, commits, seen=frozenset()):
    pid = row["pid"]
    if pid in seen:
        yield "cycle"
        return
    label = (row["role"] or row["backend_type"]) + "/" + row["wait"]
    if pid in commits:
        label += "/commit"
    if row["locks"]:
        label += "/" + "+".join(sorted(row["locks"]))
    if not row["blockers"]:
        yield label
    for other in set(row["blockers"]):
        if other not in processes:
            yield label + " > unknown"
        else:
            for tail in chain(processes[other], processes, commits, seen | {pid}):
                yield label + " > " + tail


def strip_ids(rows):
    for row in rows:
        writer = row.get("chat-write", {})
        for key in list(writer):
            if key.endswith("_pid"):
                del writer[key]


def correlate(storage, rows, linux):
    phases = storage["phases"]
    intervals = []
    missing = 0
    writes = [r for r in rows if r["operation"] in ("send", "retry")]
    for row in writes:
        writer = row.get("chat-write", {})
        if (
            not {"admission_start_us", "admitted_us", "released_us", "commit_count"}
            <= writer.keys()
        ):
            missing += 1
            continue
        start, admitted, released = (
            writer[k] for k in ("admission_start_us", "admitted_us", "released_us")
        )
        if not 0 < start <= admitted <= released or (
            linux and not phases["offer"] <= start <= released <= phases["responses"]
        ):
            raise ValueError("Inconsistent Go and coordinator clocks")
        previous = admitted
        if not writer["commit_count"] and row["status"] in (200, 201):
            missing += 1
            continue
        row["commit_waits"] = []
        for i in range(writer["commit_count"]):
            prefix = f"commit_{i}_"
            begin, end, pid, ok = (
                writer[prefix + key] for key in ("start_us", "end_us", "pid", "ok")
            )
            if not previous <= begin <= end <= released or not pid or ok != 1:
                raise ValueError("Invalid PostgreSQL commit trace")
            previous = end
            waits = Counter()
            row["commit_waits"].append(waits)
            intervals.append((begin, end, pid, waits))

    # Process IDs are local to PostgreSQL containers. Only the Chat cluster
    # can own this command; never follow blockers across instance boundaries.
    if "instances" in storage:
        expected = storage["instances"].keys()
        if storage["chat_instance"] not in expected or any(
            sample["instances"].keys() != expected for sample in storage["samples"]
        ):
            raise ValueError("Unexpected PostgreSQL instance in trace")
        ambiguous_count = 0
        for name in storage["instances"]:
            samples = [sample["instances"][name] for sample in storage["samples"]]
            ambiguous_count += match_activity(
                samples, intervals if linux and name == storage["chat_instance"] else ()
            )
    else:
        ambiguous_count = match_activity(storage["samples"], intervals if linux else ())
    storage["coverage"] = {
        "linux_clock": linux,
        "requests": len(rows),
        "writes": len(writes),
        "missing_writes": missing,
        "ring_at_capacity": len(writes) >= 2048,
        "commits": len(intervals),
        "sampled_commits": sum(bool(waits) for _, _, _, waits in intervals),
        "ambiguous_processes": ambiguous_count,
    }


def match_activity(samples, intervals):
    # A sampled PID that has changed owner at any point in this short run
    # is ambiguous. Keep the aggregate, never attribute it to a transaction.
    lifetimes = defaultdict(set)
    for sample in samples:
        for row in sample.get("activity", []):
            lifetimes[row["pid"]].add(row["backend_start_us"])
    reused = {pid for pid, times in lifetimes.items() if len(times) != 1 or None in times}
    for sample in samples:
        if "activity" not in sample:
            continue
        processes = {row["pid"]: row for row in sample.pop("activity")}
        a, b = sample["activity_start_us"], sample["activity_end_us"]
        matching = {}
        # Require the entire query interval to lie within this COMMIT.
        for begin, end, pid, waits in intervals:
            if begin <= a and b <= end and pid not in reused and pid in processes:
                process = processes[pid]
                if process["role"] == "sc_chat_write" and process["state"] == "active":
                    waits[process["wait"]] += 1
                    matching[pid] = waits
        sample["waits"] = Counter(
            (r["role"] or r["backend_type"]) + "/" + (r["state"] or "-") + "/" + r["wait"]
            for r in processes.values()
        )
        sample["chains"] = Counter(
            path
            for r in processes.values()
            if r["blockers"]
            for path in chain(r, processes, matching)
        )
    return len(reused)


@asynccontextmanager
async def storage_window(options, stack, result, load):
    if not options.storage:
        yield None
        return
    result["storage"] = {}
    raw = {}
    before = await remote_load.clock_offset() if options.remote_generator else None
    try:
        async with Probe(
            stack, raw, options.storage_diagnostics, options.storage_interval_ms
        ) as probe:
            yield probe
            await probe.snapshot("drained")
        storage = raw["storage"]
        if before:
            after = await remote_load.clock_offset()
            start, end = load.generator_bounds
            storage["clock"] = {
                "before": before,
                "after": after,
                "uncertainty_us": max(before["rtt_us"], after["rtt_us"]) // 2
                + abs(after["offset_us"] - before["offset_us"]),
                "estimated_start_us": start + before["offset_us"],
                "estimated_end_us": end + after["offset_us"],
            }
        if options.storage_diagnostics:
            rows = result["requests_us"]
            correlate(storage, rows, platform.system() == "Linux")
            postgres = result["postgres"] = {"samples": 0}
            phases = storage["phases"]
            for sample in storage["samples"]:
                if phases["offer"] <= sample["start_us"] <= phases["responses"]:
                    postgres["samples"] += 1
                    for db in sample.get("instances", {"db": sample}).values():
                        for label, count in db["waits"].items():
                            role, state, wait = label.split("/")
                            postgres.setdefault(role, Counter())[state + " " + wait] += count
            coverage = storage["coverage"]
            coverage["missing_requests"] = sum(
                sum(counts.values()) for counts in load.result()["operations"].values()
            ) - len(rows)
            if (
                coverage["missing_writes"]
                or coverage["missing_requests"]
                or coverage["ring_at_capacity"]
            ):
                load.errors["incomplete_storage_trace"] += 1
        if load.result()["milliseconds"]["schedule"]["p95"] > 50:
            load.errors["slow_generator"] += 1
        result["storage"] = storage
    finally:
        strip_ids(result.get("requests_us", []))

"""Reconcile matched Chat timing samples without exporting correlation IDs."""

import argparse
import json
from math import ceil
from pathlib import Path
from statistics import mean

from compare_chat_read import require, window
from fixture import GROUPS
from read_metrics import postgres_usage

# These are nested durations. For example, identity is part of total and
# previews includes SQL, so summing independent stage quantiles is invalid.
WRITER = "total wait identity execute pool_acquire batch lock_chats receipt sql access advance insert journal commit view"
INBOX = "total resolve security cache_read chat list_total list_json decode assemble cache_write sort render"
READER = "total decode pool_acquire begin query sql entries previews commit encode write"
SESSION = (
    "acquire pool_wait connect ping begin sql touch commit validate preview preview_total "
    "preview_acquire preview_pool_wait preview_connect preview_ping preview_begin "
    "preview_sql preview_commit"
)


def resolver_time(server):
    # Split mode has two HTTP requests per list. In combined mode the preview
    # and any repeated attempts are already included in the recorded total.
    return server["total"] + server.get("preview_total", 0)


def resolver_coverage(row, resolver):
    """Keep missing traces visible alongside counters from the actual resolver."""
    coverage = {}
    for action, statuses in row["operations"].items():
        records = [
            request[resolver]
            for request in row["requests_us"]
            if request["operation"] == action and "total" in request.get(resolver, {})
        ]
        coverage[action] = {
            "requests": sum(statuses.values()),
            "matched": len(records),
            "attempts": sum(r.get("attempts", 0) for r in records),
            "preview_attempts": sum(r.get("preview_attempts", 0) for r in records),
        }
    return coverage


def stages(row, owner):
    client = row["client"]
    resolver = "session" if "session" in row else "identity"
    server = row[resolver]
    out = {
        "client": client["total"],
        "with_json": client["total"] + client.get("json", 0),
        "outside_owner": client["total"] - row[owner]["total"],
        resolver + "_server": resolver_time(server),
    }
    if "sent" in client:
        out["before_sent"] = client["sent"]
    sections = {resolver: SESSION}
    if owner == "inbox":
        sections.update({"inbox": INBOX, "chat-read": READER})
        out["snapshot_rpc_overhead"] = row[owner]["chat"] - row["chat-read"]["total"]
        if row[owner].get("preview_hits") == row[owner]["rows"]:
            # A fully reused snapshot skips the preview query altogether.
            out["chat-read.previews"] = 0
    else:
        sections[owner] = WRITER
    for role, keys in sections.items():
        for key in keys.split():
            if key in row[role]:
                out[f"{role}.{key}"] = row[role][key]
    return {k: round(v / 1000, 3) for k, v in out.items()}


def profile(row, operation, owner, limit):
    requests = [r for r in row["requests_us"] if r["operation"] == operation]
    expected = sum(row["operations"][operation].values())
    require(len(requests) == expected, "Missing generator timings")
    resolver = "session" if any("session" in r for r in requests) else "identity"
    required = {owner, resolver}
    if operation == "list":
        required.add("chat-read")
    usable = [r for r in requests if all("total" in r.get(role, {}) for role in required)]
    result = {"requests": expected, "matched": len(usable)}
    if "session_rpc" in row:
        result["resolver"] = resolver
        result["with_preview_sql"] = sum("preview_sql" in r[resolver] for r in usable)
        result["with_touch"] = sum("touch" in r[resolver] for r in usable)
        result["rpc_retries"] = sum(
            max(r[resolver].get(key, 0) - 1, 0)
            for key in ("attempts", "preview_attempts")
            for r in usable
        )
    if len(usable) != expected:
        return result
    if "session_rpc" in row:
        # Stage-specific distributions differ from the timings of the request
        # occupying p95 on the client. Never sum independent percentiles.
        percentiles = {}
        for field in ("total " + SESSION).split():
            values = sorted(
                resolver_time(r[resolver]) if field == "total" else r[resolver][field]
                for r in usable
                if field in r[resolver]
            )
            if values:
                percentiles[field] = {
                    "n": len(values),
                    "p95_ms": round(values[ceil(len(values) * 0.95) - 1] / 1000, 3),
                }
        result["resolver_stages"] = percentiles
    if operation == "list":
        inbox = row.get("server", {}).get("inbox", {})
        require(
            not inbox.get("invalid_snapshot")
            and not inbox.get("list_retry")
            and inbox.get("list_total", {}).get("n", expected) == expected,
            "Repeated snapshot cannot be attributed to a single reader request",
        )
    data = sorted((stages(r, owner) for r in usable), key=lambda r: r["client"])
    # Use the same HTTP boundary as verify_window, before client JSON parsing.
    result["at_p95_ms"] = data[ceil(len(data) * 0.95) - 1]
    slow = [r for r in data if r["client"] > limit]
    result["above_target"] = len(slow)
    for name, group in (("mean_ms", data), ("slow_mean_ms", slow)):
        if group:
            result[name] = {
                k: round(mean(x[k] for x in group), 3)
                for k in group[0]
                if all(k in x for x in group)
            }
    if operation == "list":
        result["at_max_ms"] = data[-1]
        result["snapshot_mean_bytes"] = round(mean(r[owner]["list_response_bytes"] for r in usable))
        result["preview_hits"] = sum(r[owner].get("preview_hits", 0) for r in usable)
        result["rows"] = sum(r[owner]["rows"] for r in usable)
        result["preview_queries"] = sum("previews" in r["chat-read"] for r in usable)
        result["no_preview_reuse"] = sum(not r[owner].get("preview_hits", 0) for r in usable)
    if owner == "chat-write":
        result["queued"] = sum(r[owner]["wait"] > 0 for r in usable)
        result["pool_above_10_ms"] = sum(r[owner]["pool_acquire"] > 10_000 for r in usable)
        result["commit_max_ms"] = max(r[owner]["commit"] for r in usable) / 1000
        result["slow_commits_ms"] = [
            {
                "start": r["client"]["offset"] / 1000,
                "commit": r[owner]["commit"] / 1000,
                "wait": r[owner]["wait"] / 1000,
                "client": r["client"]["total"] / 1000,
            }
            for r in usable
            if r[owner]["commit"] > limit * 1000
        ]
    return result


def summarize(report):
    queues = report["queues"]
    require(
        report["complete"]
        and report["strict"]
        and not report["recover"]
        and report["publication"] == "normal"
        and report["chat_read"] == "both"
        and report["chat_workers"] == 1
        and report["chat_send_concurrency"] == 4
        and report["chat_pool_limits"]
        == (
            {"chat": 7, "chat-read": 15, "chat-write": 8}
            if report["chat_write_impl"] == "go"
            else {"chat": 15, "chat-read": 15}
        )
        and report["written"] == report["accepted"] == sum(w["scheduled"] for w in report["runs"])
        and queues["inbox"] == sum(w["send_audit"]["pushes"] for w in report["runs"])
        and not queues["outbox"]
        and set(queues["lag"]) == GROUPS
        and not any(queues["lag"].values()),
        "Invalid workload or incomplete reconciliation",
    )
    expected = [
        (i + 1, mode, case, rate)
        for i in range(report["rounds"])
        for mode in (report["modes"][::-1] if i % 2 else report["modes"])
        for case in report["cases"]
        for rate in report["messages_per_second"]
    ]
    require(
        [(r["round"], r["mode"], r["case"], r["rate"]) for r in report["runs"]] == expected,
        "Wrong window order",
    )
    summary = {
        k: report[k]
        for k in (
            "started_utc",
            "finished_utc",
            "host",
            "generator",
            "seconds",
            "diagnostics",
            "backend_sha256",
            "chat_read_sha256",
            "chat_write_sha256",
            "chat_write_impl",
            "chat_send_concurrency",
            "chat_pool_limits",
            "latency_401_ms",
            "written",
            "queues",
            "passed",
        )
    }
    if "session" in report:
        summary.update({k: v for k, v in report.items() if k.startswith("session")})
    if "postgres_limits" in report.get("idle", {}):
        summary["idle_postgres_usage"] = postgres_usage(report["idle"])
    summary["windows"] = []
    for row in report["runs"]:
        # Also validate confirmation IDs, errors, reads, and reference health.
        metrics = window(row)["metrics"]
        seconds = report["seconds"]
        require(
            row["scheduled"] == seconds * row["rate"]
            and row["retries"] == seconds
            and row["client"]["send_starts_per_second"] == [row["rate"]] * seconds
            and row["postgres_peak"]["chat_total"] <= 30,
            "Mismatched schedule, retries or pool",
        )
        if report["generator"] == "ssh":
            require(row.get("reference", {}).get("unchanged"), "Missing reference health check")
        if "admission" in row:
            gate = row["admission"]
            require(
                gate["admitted"] == row["scheduled"] + seconds and not gate["rejected"],
                "Wrong admission count",
            )
        if row["case"] == "combined":
            require(
                row["operations"].get("search") == {"200": 4 * seconds}
                and row["operations"].get("denied") == {"404": 2 * ceil(seconds / 5)},
                "Missing background reads",
            )
        item = {
            key: row[key]
            for key in (
                "round",
                "mode",
                "case",
                "rate",
                "operations",
                "errors",
                "host",
                "postgres_peak",
            )
        }
        item.update(
            p95_ms={
                k: row["client"]["milliseconds_by_status"][f"{k} {code}"]["p95"]
                for k, codes in row["operations"].items()
                for code in codes
            },
            schedule_p95_ms=row["milliseconds"]["schedule"]["p95"],
            stack_cpu_s_per_1000=metrics["stack_cpu_s_per_1000"],
            waited=metrics.get("admission_waited"),
        )
        if "reference" in row:
            item["reference"] = row["reference"]
        if "postgres_limits" in row:
            item["postgres_usage"] = postgres_usage(row)
        if "session_rpc" in row:
            item["session_rpc"] = row["session_rpc"]
            item["identity_total"] = row["identity_total"]
            item["http_ms"] = row["client"]["milliseconds_by_status"]
            item["cpu_until_response_s"] = row["cpu"]["seconds"]
            item["cpu_until_drained_s"] = row["until_drained"]["cpu"]["seconds"]
            item["generator_cpu_s"] = row["cpu"]["generator_seconds"]
            item["confirmed"] = row["send_audit"]["confirmed"]
            item["notifications"] = row["send_audit"]["pushes"]
            for key in ("postgres_delta", "activity_audit", "sessions_changed"):
                if key in row:
                    item[key] = row[key]
            if "stack_pss" in row["memory"]:
                item["stack_pss"] = row["memory"]["stack_pss"]
            else:
                item["pss_mib"] = {
                    role: {k: v for k, v in data.items() if k.startswith("pss_")}
                    for role, data in row["memory"].items()
                }
        if "timings_us" in row.get("admission", {}):
            gate = row["admission"]
            item["per_post_ms_including_retries"] = {
                k: round(v / (1000 * gate["admitted"]), 3) for k, v in gate["timings_us"].items()
            }
        if report["diagnostics"]:
            require(len(row["intervals"]) == seconds, "Incomplete resource samples")
            item["pg_samples"] = row["postgres"]["samples"]
            role = "sc_chat_write" if report["chat_write_impl"] == "go" else "sc_chat"
            item["writer_pg_activity"] = row["postgres"].get(role, {})
            if "session" in report:
                resolver = "session" if report["session"] == "go" else "identity"
                item["session_pg_activity"] = row["postgres"].get("sc_" + resolver, {})
                item["resolver_coverage"] = resolver_coverage(row, resolver)
            item["loop_lag_p95_ms"] = {
                role: round(v["loop_lag"]["p95"] * 1000, 3)
                for role, v in row["server"].items()
                if "p95" in v.get("loop_lag", {})
            }
            owner = "chat-write" if report["chat_write_impl"] == "go" else "chat"
            item["send"] = profile(row, "send", owner, 300)
            if "list" in row["operations"]:
                item["list"] = profile(row, "list", "inbox", 500)
            starts = [[] for _ in row["intervals"]]
            for req in row["requests_us"]:
                if req["operation"] == "send":
                    client = req["client"]
                    # The microsecond rounding may land on the final deadline.
                    second = min(seconds - 1, client["offset"] // 1_000_000)
                    starts[second].append(client["total"])
            item["intervals"] = [
                {
                    "end": x["end_s"],
                    "send_max_ms": round(max(sent) / 1000, 2) if sent else None,
                    "slow_sends": sum(us > 300_000 for us in sent),
                    "cpu": {
                        k: round(v, 3)
                        for k, v in x["cpu_s"].items()
                        if k
                        in {
                            "chat",
                            "chat-read",
                            "chat-write",
                            "db",
                            "db-chat",
                            "db-notifications",
                            "identity",
                            "session",
                            "kafka",
                            "inbox",
                        }
                    },
                    "pressure_us": x["pressure_us"],
                }
                for x, sent in zip(row["intervals"], starts, strict=True)
            ]
        summary["windows"].append(item)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", type=Path, nargs="+")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    results = [summarize(json.loads(p.read_text())) for p in args.reports]
    args.output.write_text(json.dumps(results, indent=2) + "\n")

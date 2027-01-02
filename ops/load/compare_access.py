"""Paired Chat Read access results. Changes are percent B vs A, except MiB deltas."""

import argparse
import json
import re
from collections import defaultdict
from pathlib import Path
from statistics import median

import access_metrics
import compare_realtime
from realtime_pilot import stages, validate_window

NAME = re.compile(
    r"access-(scout|control|main|fast|features|reconnect)(50|100|102|300)-([1-6])([AB])"
)
OWNERS = {"A": "chat", "B": "chat-read"}


def comparable(run):
    owner = run["access_owner"]
    if (
        run["extra_rows"]
        or run["close"]["errors"]
        or run["access_errors"]
        or access_metrics.routing(run["access"], owner, "final")[1]
        or any(run["final_queues"]["lag"].values())
    ):
        return False
    expected = stages(run["series"], run["connections"])
    if run["windows"].keys() != expected.keys():
        return False
    previous = 0
    for name, (phase, seconds, count, rate) in expected.items():
        w = run["windows"][name]
        if (
            (w["phase"], w["seconds"], w["requested"], w["rate"]) != (phase, seconds, count, rate)
            or not w["presence"]
            or w.get("first_loss_s") is not None
            or validate_window(w, count, True)
            or access_metrics.routing(w["access"], owner, phase)[1]
            or w["pss"]["access_group"]["missing"]
            or w["pss"]["stack"]["missing"]
        ):
            return False
        if phase in ("connect", "reconnect", "transition"):
            new = (
                count - previous
                if phase == "connect"
                else (100 if phase == "transition" else count)
            )
            if not (
                w["sockets"].get("attempted") == w["sockets"].get("ready") == new
                and w["read_reasons"].get("ready") == new
            ):
                return False
            previous = count
        if phase == "mixed":
            messages = seconds * rate
            # At 50/100 WSS all traffic is private. Otherwise every twentieth
            # message (starting at zero) goes to the connected group members.
            hints = messages * 2 + max(0, count - 102) * ((messages + 19) // 20)
            if not (
                w["accepted"] == w["delivered"] == messages
                and w["retries"] == seconds
                and w["sockets"]["hints_expected"] == w["sockets"]["hints_covered"] == hints
                and all(
                    w["operations"].get(op, {}).get("200") == seconds for op in ("list", "history")
                )
                and not any(w["queues"]["lag"].values())
            ):
                return False
    return True


def metrics(window, owner):
    result = compare_realtime.metrics(window, combined=access_metrics.ROLES)
    for service in (*access_metrics.ROLES, "db", "stack"):
        result[service + "_cpu_s"] = window["cpu_s"][service]
    result["combined_cpu_s"] = sum(window["cpu_s"][key] for key in access_metrics.ROLES)
    result["combined_peak_mib"] = window["pss"]["access_group"]["peak_mib"]
    result.update(window["database"])
    if window["phase"] == "mixed":
        result["delivered_per_s"] = window["delivered"] / window["duration_s"]
        elapsed = window["milliseconds"]["elapsed"]["p100"]
        result["accepted_per_s"] = window["accepted"] * 1000 / elapsed
    counts = window["access"]
    for method, client in access_metrics.CLIENTS.items():
        caller = f"{client}_{method}"
        server = f"{owner}_{method}"
        calls = counts[caller]
        result[method + "_calls"] = calls
        result[method + "_checks"] = counts[caller + "_checks"]
        result[method + "_retries"] = counts[caller + "_retries"]
        result[method + "_results"] = counts[server + "_results"]
        if calls:
            result[method + "_checks_per_call"] = counts[caller + "_checks"] / calls
            result[method + "_http_wait_us"] = counts[caller + "_pool_us"] / calls
            result[method + "_client_us"] = counts[caller + "_rpc_us"] / calls
        if n := counts[server]:
            result[method + "_db_wait_us"] = counts[server + "_pool_us"] / n
            result[method + "_sql_us"] = counts[server + "_sql_us"] / n
            result[method + "_server_us"] = counts[server + "_rpc_us"] / n
    return result


def summary(values):
    return {
        "n": len(values),
        "median": round(median(values), 4),
        "min": round(min(values), 4),
        "max": round(max(values), 4),
    }


def compare(runs):
    blocks = defaultdict(dict)
    signatures = {}
    results = {}
    for name, run in sorted(runs.items()):
        match = NAME.fullmatch(name)
        if not match or (run["series"], str(run["connections"])) != (match[1], match[2]):
            raise ValueError("Unexpected access result: " + name)
        series = match[1] + match[2]
        status = results.setdefault(series, {"runs": {}})["runs"]
        status[match[3] + match[4]] = "incomplete"
        if not run.get("complete"):
            continue
        if not compare_realtime.verified_workload(run):
            status[match[3] + match[4]] = "excluded"
            continue
        if run["access_owner"] != OWNERS[match[4]] or run["pool_limits"] != {
            "chat": 7,
            "chat-read": 15,
            "chat-write": 8,
        }:
            raise ValueError("Unexpected access route or pool: " + name)
        signature = compare_realtime.deployment(run)
        if signatures.setdefault(series, signature) != signature:
            raise ValueError("Different builds or preparation within series: " + name)
        if not run["passed"] or not comparable(run):
            status[match[3] + match[4]] = "excluded"
            continue
        status[match[3] + match[4]] = "unpaired"
        blocks[series, match[3]][match[4]] = run

    samples = defaultdict(list)
    for (series, block), pair in blocks.items():
        if pair.keys() != OWNERS.keys():
            continue
        for variant in pair:
            results[series]["runs"][block + variant] = "paired"
        for phase in pair["A"]["windows"]:
            a, b = (metrics(pair[v]["windows"][phase], OWNERS[v]) for v in "AB")
            for key in sorted(a.keys() & b.keys()):
                samples[series, phase, key, "A"].append(a[key])
                samples[series, phase, key, "B"].append(b[key])
                if key.endswith("_mib"):
                    change = b[key] - a[key]
                elif a[key]:
                    change = (b[key] - a[key]) * 100 / a[key]
                else:
                    continue
                samples[series, phase, key, "B-vs-A"].append(change)
    for (series, phase, metric, group), values in samples.items():
        row = summary(values)
        if group == "B-vs-A":
            row["decreased"] = sum(x < 0 for x in values)
        results[series].setdefault(group, {}).setdefault(phase, {})[metric] = row
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--archive", type=Path)
    args = parser.parse_args()
    evidence = compare_realtime.archive(args.source, NAME)
    if not evidence["runs"] and not evidence["attempts"] and not evidence.get("diagnostics"):
        parser.error("No access attempts found")
    if args.archive:
        args.archive.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(compare(evidence["runs"]), indent=2))

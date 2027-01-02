"""Summarize independent A/B/C blocks without pooling percentiles or exposing requests."""

import argparse
import json
from pathlib import Path
from statistics import median

from compare_chat_read import COMMON, require
from compare_chat_write import summarize_writer
from session_metrics import check_routing

MODES = {"split": "A", "combined": "B", "go": "C"}
MATCH = (*COMMON, "chat_read_sha256", "chat_write_sha256", "session_workload")
SESSION = (
    "session",
    "session_pool_limits",
    "session_image",
    "session_sha256",
    "session_binary_sha256",
)


def http_metrics(row, window):
    """Use the same HTTP response times as the latency gates, excluding JSON checks."""
    data = row["client"]["milliseconds_by_status"]
    expected = {
        f"{action} {status}": count
        for action, statuses in row["operations"].items()
        for status, count in statuses.items()
    }
    require(
        {name: stats["n"] for name, stats in data.items()} == expected,
        "Missing HTTP timing samples",
    )
    window["http_ms"] = data
    for name, stats in data.items():
        action, _ = name.split()
        for percentile in ("p50", "p95", "p99"):
            window["metrics"][f"{action}_{percentile}_ms"] = stats[percentile]


def summarize(report):
    """Reuse the message, retry, admission, queue and notification checks of Chat Write."""
    mode = report["session"]
    # Old Identity-only runs have no Session process. All current runs need it for WSS.
    has_session = mode == "go" or bool(report["session_image"])
    require(
        report["complete"]
        and not report["diagnostics"]
        and report["chat_read"] == "both"
        and report["chat_write_impl"] == "go"
        and report["modes"] == ["v1"]
        and report["rounds"] == 1
        and report["latency_401_ms"]["n"] == 15
        and [w["operations"] for w in report["warmup"]]
        == [{"history": {"200": 1}, "list": {"200": 1}}]
        and not any(w.get("errors") for w in report["warmup"])
        and report["session_workload"] in ("activity", "standard")
        and mode in MODES
        and report["session_pool_limits"]
        == {"identity": 7 if has_session else 15, "session": 8 if has_session else 0}
        and all(bool(report[key]) == has_session for key in SESSION[2:]),
        "Invalid Session configuration, incomplete or diagnostic run",
    )
    result = summarize_writer(report)
    result.update({k: report[k] for k in (*SESSION, "identity_image")})
    activity = report["session_workload"] == "activity"
    if activity:
        require(
            report.get("session_denials") == {"revoked_web": 401, "expired_ios": 401},
            "Missing Session denials",
        )
        result["session_denials"] = report["session_denials"]
    if "idle" in report:
        idle = report["idle"]
        require(idle["reference"]["unchanged"], "Reference changed at idle")
        result["idle"].update(
            identity_total=idle["identity_total"],
            identity_cpu_pct=round(
                100 * idle["identity_total"]["cpu_seconds"] / idle["seconds"], 3
            ),
            identity_pss_mib=idle["identity_total"]["pss_end_mib"],
            cpu_s=idle["cpu"]["seconds"],
            pss_mib={
                role: {k: v for k, v in data.items() if k.startswith("pss_")}
                for role, data in idle["memory"].items()
            },
            host=idle["host"],
        )
    for row in report["runs"]:
        window = result["windows"][f"{row['case']}_{row['rate']}"]
        peak = window["postgres_peak"]
        require(
            row["reference"]["unchanged"]
            and row["mode"] == "v1"
            and ("session" in window["cpu_until_drained_s"]) == has_session
            and peak["identity_total"] <= 15
            and all(peak.get(k, 0) <= limit for k, limit in report["session_pool_limits"].items()),
            "Reference changed or resource limits violated",
        )
        check_routing(mode, row["session_rpc"], row["operations"])
        require(
            row["scheduled"] == report["seconds"] * row["rate"]
            and row["milliseconds"]["schedule"]["p95"] <= 50,
            "Incomplete or late schedule",
        )
        http_metrics(row, window)
        totals = row["identity_total"]
        confirmations = window["confirmed"]
        seconds = sum(
            window["cpu_until_drained_s"].get(role, 0) for role in ("identity", "session")
        )
        cost = round(1000 * seconds / confirmations, 3)
        require(
            cost == totals["cpu_seconds_per_1000_confirmed"]["identity_total"],
            "Inconsistent cost of Identity and Session",
        )
        window.update(
            identity_total=totals,
            session_rpc=row["session_rpc"],
            cpu_until_response_s=row["cpu"]["seconds"],
            send_in_flight_peak=row["client"]["send_in_flight_peak"],
            send_audit=row["send_audit"],
        )
        window["metrics"].update(
            identity_cpu_s_per_1000=cost,
            identity_cpu_to_response_s_per_1000=round(
                1000 * totals["cpu_seconds"] / confirmations, 3
            ),
            confirmed_per_s=round(confirmations / row["seconds"], 3),
            identity_pss_mib=totals["pss_end_mib"],
            identity_peak_mib=totals["pss_peak_mib"],
            identity_postgres_peak=peak["identity_total"],
        )
        updates = row["session_rpc"]["updated"]
        if activity:
            audit = row["activity_audit"]
            require(
                updates >= row["sessions_changed"] >= audit["eligible_senders"] > 0
                and audit["eligible_senders"] == audit["changed_eligible_senders"]
                and audit["web_sends"] + audit["ios_sends"] == confirmations
                and not audit["premature_updates"],
                "Activity audit failed",
            )
            window["activity_audit"] = audit
            window["sessions_changed"] = row["sessions_changed"]
        else:
            require(not updates, "Unexpected activity update")
    return result


def distribution(values):
    return {"median": median(values), "min": min(values), "max": max(values)}


def paired(blocks, get_metrics):
    rows = [{mode: get_metrics(run) for mode, run in block.items()} for block in blocks]
    result = {}
    for key in rows[0]["A"]:
        # Report unavailable measurements explicitly. Never replace a missing PSS by zero.
        values = {mode: [row[mode][key] for row in rows] for mode in "ABC"}
        if any(None in group for group in values.values()):
            result[key] = None
            continue
        data = {mode: distribution(group) for mode, group in values.items()}
        for pair in ("AB", "BC", "AC"):
            base, candidate = [values[mode] for mode in pair]
            if key.endswith("_mib"):
                unit = "mib"
                changes = [round(y - x, 3) for x, y in zip(base, candidate, strict=True)]
            elif 0 not in base:
                unit = "pct"
                changes = [
                    round(100 * (y / x - 1), 3) for x, y in zip(base, candidate, strict=True)
                ]
            else:
                continue
            data[f"{pair}_{unit}"] = {"blocks": changes, **distribution(changes)}
        result[key] = data
    return result


def compare(reports):
    require(len(reports) > 0 and len(reports) % 3 == 0, "Pass complete blocks of three runs")
    require(len({r["started_utc"] for r in reports}) == len(reports), "Duplicate run")
    config = {k: reports[0][k] for k in MATCH}
    require(all(all(r[k] == v for k, v in config.items()) for r in reports), "Mixed configurations")
    runs = [summarize(r) for r in reports]
    require(
        len({(r["session_sha256"], r["session_binary_sha256"]) for r in runs if r["session_image"]})
        == 1,
        "Different Session builds",
    )
    blocks = []
    for i in range(0, len(runs), 3):
        block = {MODES[r["session"]]: r for r in runs[i : i + 3]}
        require(len(block) == 3, "Missing Session variant")
        blocks.append(block)
    output = {"config": config, "order": ["".join(b) for b in blocks], "runs": runs}
    if any("idle" in r for r in runs):
        require(all("idle" in r for r in runs), "Missing idle window")
        durations = [r["idle"]["seconds"] for r in runs]
        require(max(durations) - min(durations) < 1, "Different idle durations")
        output["idle"] = paired(
            blocks,
            lambda r: {
                k: r["idle"][k] for k in ("identity_cpu_pct", "identity_pss_mib", "stack_cpu_pct")
            },
        )
    output["windows"] = {
        case: paired(blocks, lambda r, case=case: r["windows"][case]["metrics"])
        for case in runs[0]["windows"]
    }
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", type=Path, nargs="+")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.write_text(
        json.dumps(compare([json.loads(p.read_text()) for p in args.reports]), indent=2) + "\n"
    )

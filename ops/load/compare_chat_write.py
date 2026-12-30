"""Compare matched Chat Write windows after reconciling messages and notifications."""

import argparse
import json
from pathlib import Path

from compare_chat_read import COMMON, compare_runs, require, summarize
from fixture import GROUPS
from read_metrics import chat_usage


def summarize_writer(report):
    go = report["chat_write_impl"] == "go"
    owner = "chat-write" if go else "chat"
    expected_limits = {"chat": 7, "chat-write": 8} if go else {"chat": 15}
    require(
        report["chat_write"] in (("send", "all") if go else ("off",))
        and report["chat_read_impl"] == "go"
        and report["chat_workers"] == 1
        and report["chat_send_concurrency"] == 4
        and report["chat_pool_limits"] == expected_limits | {"chat-read": 15}
        and not report["recover"]
        and report["publication"] == "normal"
        and report["strict"],
        "Different writer configuration or safety checks disabled",
    )
    require(
        set(report["queues"]["lag"]) == GROUPS
        and report["queues"]["inbox"] == sum(w["send_audit"]["pushes"] for w in report["runs"]),
        "Missing consumer or incorrect notification count",
    )
    result = summarize(report)
    for key in ("chat_write_impl", "chat_write_sha256", "chat_write", "chat_pool_limits"):
        result[key] = report[key]
    if go:
        result["chat_write_image"] = report["chat_write_image"]
    if "idle" in report:
        idle = report["idle"]
        usage = chat_usage(idle)
        result["idle"].update(
            writer_cpu_pct=round(100 * idle["cpu"]["seconds"][owner] / idle["seconds"], 3),
            writer_pss_mib=idle["memory"][owner]["pss_end_mib"],
            chat_total_cpu_pct=round(100 * usage["cpu_seconds"] / idle["seconds"], 3),
            chat_total_pss_mib=usage["pss_end_mib"],
        )
    seconds = report["seconds"]
    result["warmup"] = [row["operations"] for row in report["warmup"]]
    for row in report["runs"]:
        window = result["windows"][f"{row['case']}_{row['rate']}"]
        gate = row["admission"]
        require(
            row["retries"] == seconds
            and gate["admitted"] == row["scheduled"] + seconds
            and gate["rejected"] == 0
            and row["client"]["send_starts_per_second"] == [row["rate"]] * seconds
            and row["postgres_peak"]["chat_total"] <= 30,
            "Mismatched admission, generator or pool budget",
        )
        if row["case"] == "combined":
            require(
                row["operations"].get("search") == {"200": 4 * seconds}
                and row["operations"].get("denied") == {"404": 2 * ((seconds + 4) // 5)},
                "Incomplete background traffic",
            )
        cpu = row["until_drained"]["cpu"]["seconds"]
        window["metrics"].update(
            writer_pss_mib=row["memory"][owner]["pss_end_mib"],
            writer_cpu_s=cpu[owner],
            writer_cpu_s_per_1000=round(cpu[owner] * 1000 / row["scheduled"], 3),
            stack_cpu_to_response_s_per_1000=round(
                row["cpu"]["stack_seconds"] * 1000 / row["scheduled"], 3
            ),
            drain_s=row["drain"]["seconds"],
            **{
                f"{key}_p99_ms": value["p99"]
                for key, value in row["milliseconds"].items()
                if key in ("send", "list", "history", "search", "schedule")
            },
        )
        window["retry_ms"] = row["client"]["milliseconds_by_status"]["retry 200"]
        window["generator_cpu_s"] = row["cpu"]["generator_seconds"]
        window["outbox_end"] = row["outbox_end"]
        window["postgres_peak"] = row["postgres_peak"]
        window["cpu_until_drained_s"] = cpu
        window["pss_mib"] = {
            role: {k: v for k, v in data.items() if k.startswith("pss_")}
            for role, data in row["memory"].items()
        }
        window["admission"] = gate
        window["notifications"] = row["send_audit"]["pushes"]
    return result


def compare(reports):
    require(len({r["chat_write"] for r in reports}) == 2, "Use a single candidate mode")
    result = compare_runs(
        reports,
        service="chat_write",
        fields=(*COMMON, "chat_read_sha256"),
        summarize_run=summarize_writer,
    )
    warmup = result["runs"][0]["warmup"]
    require(all(run["warmup"] == warmup for run in result["runs"]), "Different warmup requests")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pairs", type=Path, nargs="+")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    summary = compare([json.loads(path.read_text()) for path in args.pairs])
    args.output.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")

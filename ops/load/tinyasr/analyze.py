"""Convert pilot JSONL to timing data and word errors, omitting recordings and text."""

import argparse
import json
import re
from pathlib import Path
from statistics import median


def tokens(text):
    return re.findall(r"[^\W_]+", text.casefold().replace("ё", "е"))


def errors(source, prediction):
    # Unit-cost insertions, substitutions and deletions at word boundaries.
    row = list(range(len(prediction) + 1))
    for i, expected in enumerate(source, 1):
        next_row = [i]
        for j, word in enumerate(prediction, 1):
            next_row.append(min(row[j] + 1, next_row[-1] + 1, row[j - 1] + int(expected != word)))
        row = next_row
    return row[-1]


def score(rows):
    words = sum(row["words"] for row in rows)
    distance = sum(row["edits"] for row in rows)
    return {
        "n": len(rows),
        "exact": sum(row["edits"] == 0 for row in rows),
        "words": words,
        "edits": distance,
        "wer_pct": round(distance * 100 / words, 2),
        "median_s": round(median(row["seconds"] for row in rows), 4),
    }


def read_run(file, reference):
    rows = [json.loads(line) for line in file.read_text().splitlines()]
    if not rows or not rows[-1].get("reference_unchanged"):
        raise ValueError(f"{file.name}: missing host validation")
    for row in rows:
        if "file" in row:
            expected = tokens(reference[row["file"]])
            prediction = tokens(row.pop("text"))
            row.update(
                words=len(expected), edits=errors(expected, prediction), empty=not prediction
            )
        if "cpu_s" in row:
            row["cpu_pct"] = round(
                row["cpu_s"] * 100 / (row["idle_s"] if "idle_s" in row else row["seconds"]), 4
            )
    return {"startup": rows[0], "observations": rows[1:-1], "host": rows[-1]}


def score_golos(run, *, threads, beam):
    if run["startup"]["threads"] != threads or run["startup"]["beam"] != beam:
        raise ValueError("Unexpected configuration for public recordings")
    rows = run["observations"]
    groups = ("crowd", "farfield")
    names = [f"{group}-{i:02}" for group in groups for i in range(12)]
    if [r["file"] for r in rows] != names or any(r["prompt"] for r in rows):
        raise ValueError("Unexpected recordings or hints in public sample")
    for group in groups:
        run[group] = score([r for r in rows if r["file"].startswith(group)])
    run["total"] = score(rows)


def references(voices):
    reference = {
        Path(k).stem: v for k, v in json.loads((voices / "reference.json").read_text()).items()
    }
    reference.update(json.loads((voices / "golos-reference.json").read_text()))
    return reference


def worker_quality(data, voices):
    reference = references(voices)
    runs = {}
    for name in ("golos", "quality", "clean"):
        runs[name] = read_run(data / f"{name}t1.jsonl", reference)
        start = runs[name]["startup"]
        if start["threads"] != 1 or start["beam"] != 1:
            raise ValueError(f"Unexpected worker configuration in {name}")
    score_golos(runs["golos"], threads=1, beam=1)
    for name, files in (
        ("quality", [("noisy-30", False), ("tech", False), ("tech", True)]),
        ("clean", [(f"voice-{sec}", False) for sec in (5, 15, 30, 60)]),
    ):
        if [(r["file"], r["prompt"]) for r in runs[name]["observations"]] != files:
            raise ValueError(f"Missing or repeated {name} probes")
    runs["clean"]["total"] = score(runs["clean"]["observations"])
    return runs


def summarize(data, voices):
    reference = references(voices)
    runs = {}
    for name in ("t1", "t2", "t4", "quality", "golos"):
        runs[name] = read_run(data / f"{name}.jsonl", reference)
        expected_threads = int(name[1]) if name.startswith("t") else 2
        start = runs[name]["startup"]
        if start["threads"] != expected_threads or start["beam"] != 4:
            raise ValueError(f"Unexpected model configuration in {name}")
    if [(r["file"], r["prompt"]) for r in runs["quality"]["observations"]] != [
        ("noisy-30", False),
        ("tech", False),
        ("tech", True),
    ]:
        raise ValueError("Missing or repeated quality probes")
    for name in ("t1", "t2", "t4"):
        run = runs[name]
        rows = run["observations"]
        jobs = [row for row in rows if "file" in row]
        expected = [f"voice-{sec}" for sec in (5, 15, 30, 60, 30, 30, 300)]
        if (
            [row["file"] for row in jobs] != expected
            or any(row["prompt"] for row in jobs)
            or sum("idle_s" in row for row in rows) != 2
        ):
            raise ValueError(f"Incomplete run {name}")
        probes = [r for r in jobs if r["file"] == "voice-30"]
        run["median_30"] = {
            k: median(r[k] for r in probes) for k in ("seconds", "cpu_s", "cpu_pct")
        }
        run["unique_clean"] = score(jobs[:4])
    score_golos(runs["golos"], threads=2, beam=4)
    if (data / "golos4.jsonl").exists() or (data / "golos4beam1.jsonl").exists():
        for name, beam in (("golos4", 4), ("golos4beam1", 1)):
            runs[name] = read_run(data / f"{name}.jsonl", reference)
            score_golos(runs[name], threads=4, beam=beam)
    if (data / "beam1.jsonl").exists():
        extra = read_run(data / "beam1.jsonl", reference)
        rows = extra["observations"]
        if (
            extra["startup"]["threads"] != 4
            or extra["startup"]["beam"] != 1
            or [row["file"] for row in rows] != ["voice-30"] * 3
        ):
            raise ValueError("Unexpected beam width comparison")
        runs["beam1"] = extra
    return runs


def mixed(report, *, interrupted=False):
    if report["series"] != "asr" or report["connections"] != 102:
        raise ValueError("Unexpected workload")
    if report["complete"] == interrupted:
        raise ValueError("Keep interrupted runs separate from complete ASR comparisons")
    storage = report["storage"]
    if not storage["cleaned"] or not storage["reference_unchanged"]:
        raise ValueError("Check stand cleanup and the reference application")
    keep = (
        "duration_s",
        "wss",
        "accepted",
        "delivered",
        "retries",
        "operations",
        "errors",
        "asr",
        "host",
        "reference",
        "queues",
        "pongs",
        "states",
        "signals",
        "rate",
        "seconds",
    )
    windows = {}
    sequence = ("connect", "stable", "A1", "B1", "B2", "A2")
    rows = report["windows"]
    if tuple(rows) != (sequence[: len(rows)] if interrupted else sequence):
        raise ValueError("Unexpected ABBA sequence")
    for name, row in rows.items():
        window = {k: row[k] for k in keep if k in row}
        window["milliseconds"] = {
            k: v
            for k, v in row["milliseconds"].items()
            if k in ("send", "display", "list", "history", "schedule", "presence", "events")
        }
        window["stack_cpu_pct"] = round(100 * row["cpu_s"]["stack"] / row["duration_s"], 2)
        window["renewed"] = row["rpc"].get("renewed", 0)
        windows[name] = window
    return {
        "complete": report["complete"],
        "passed": report["passed"],
        "error": report.get("error"),
        "cleaned": storage["cleaned"],
        "reference_unchanged": storage["reference_unchanged"],
        "rtt_ms": report["rtt_ms"],
        "windows": windows,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path)
    parser.add_argument("voices", type=Path)
    parser.add_argument("--chat", type=Path)
    parser.add_argument("--interrupted", type=Path)
    parser.add_argument("--worker-config", action="store_true")
    args = parser.parse_args()
    result = (worker_quality if args.worker_config else summarize)(args.data, args.voices)
    if args.chat:
        result["chat"] = mixed(json.loads(args.chat.read_text()))
    if args.interrupted:
        result["interrupted"] = mixed(json.loads(args.interrupted.read_text()), interrupted=True)
    print(json.dumps(result, ensure_ascii=False, indent=2))

"""Run sequential, guarded Profile experiments with the load generator outside the Pi."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ORDER = ("BC", "CB") * 3
OWNERS = {"B": "profile", "C": "identity"}
BLOCKS = {"scout": 1, "read": 6, "mixed": 6, "control": 3, "fast": 3, "background": 3}


def windows(series, number):
    if series == "background":
        for stopped in (number % 2 == 0, number % 2 != 0):
            yield f"background{number}" + ("Off" if stopped else "On"), "C", stopped
    else:
        for variant in ORDER[number - 1]:
            yield f"{series}{number}{variant}", variant, False


def measure(options, series, name, variant, stopped):
    path = options.output_dir / (name + ".json")
    if path.exists():
        raise FileExistsError(f"Refusing to overwrite {path}")
    case = "combined" if series in ("scout", "mixed", "fast") else "profile"
    rates = {"scout": "5,10", "mixed": "5", "fast": "10"}.get(series, "8")
    env = dict(
        os.environ,
        LOAD_CHAT_READ="both",
        LOAD_CHAT_WORKERS="1",
        LOAD_CHAT_SEND_CONCURRENCY="4",
        LOAD_INBOX_IMPL="go",
        LOAD_SESSION="go",
        LOAD_SESSION_WORKLOAD="standard",
        LOAD_PROFILE_OWNER=OWNERS[variant],
        LOAD_PROFILE_SESSION_OWNER="identity" if series == "control" else "session",
    )
    print(f"Starting {name}", flush=True)
    job = subprocess.run(
        [
            sys.executable,
            "-u",
            str(HERE / "remote_load.py"),
            "--ssh",
            options.ssh,
            "--root",
            options.root,
            "--python",
            options.python,
            "--guard-simplechat",
            "--strict",
            "--storage",
            "--storage-topology",
            "shared",
            "--storage-settle-seconds",
            "30",
            "--modes",
            "v1",
            "--pairs",
            "1",
            "--cases",
            case,
            "--messages-per-second",
            rates,
            "--seconds",
            "15" if series == "scout" else "60",
            "--idle-seconds",
            "0" if series == "scout" else "90",
            *(["--profile-background-pair"] if series == "background" else []),
            *(["--profile-stop-after-warmup"] if stopped else []),
            "--output",
            str(path),
        ],
        env=env,
        check=False,
    )
    if job.returncode not in (0, 1) or not path.is_file():
        raise RuntimeError(f"No valid result from {name}")
    raw = json.loads(path.read_text())
    if (
        not raw.get("complete")
        or raw["profile_impl"] != "go"
        or raw["profile_owner"] != OWNERS[variant]
    ):
        raise RuntimeError(f"Stopped at {name}. Inspect the failure before repeating this block.")
    from compare_profile import compact, fingerprint, validate

    summary = validate(raw, extra=series == "scout")
    fingerprint(raw, summary)
    compact(summary)
    if series != "scout" and (
        raw.get("profile_stopped", False) != stopped
        or raw.get("profile_background_pair", False) != (series == "background")
        or variant != "C"
        and raw["profile_session_owner"] != env["LOAD_PROFILE_SESSION_OWNER"]
    ):
        raise RuntimeError(f"Unexpected run configuration for {name}")
    print(f"Verified {name}, passed={raw['passed']}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ssh", required=True)
    parser.add_argument("--root", required=True)
    parser.add_argument("--python", default="backend/.venv/bin/python")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--series", nargs="+", choices=BLOCKS, required=True)
    mutually_exclusive = parser.add_mutually_exclusive_group()
    mutually_exclusive.add_argument("--block", type=int, choices=range(1, 7))
    mutually_exclusive.add_argument(
        "--start-block",
        type=int,
        choices=range(1, 7),
        default=1,
        help="Start at this block of the first series after inspecting earlier runs",
    )
    args = parser.parse_args()
    args.output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if args.block and (
        len(args.series) != 1
        or args.series[0] in ("scout", "background")
        and args.block > BLOCKS[args.series[0]]
    ):
        parser.error("Select one valid block of one series")
    if args.start_block > BLOCKS[args.series[0]]:
        parser.error("Invalid first block")
    for idx, series in enumerate(args.series):
        first = args.start_block if idx == 0 else 1
        for number in [args.block] if args.block else range(first, BLOCKS[series] + 1):
            for name, variant, stopped in windows(series, number):
                measure(args, series, name, variant, stopped)


if __name__ == "__main__":
    main()

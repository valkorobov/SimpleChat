"""Run repeatable profiles against the local, isolated probe stack."""

import argparse
import json
import math
import subprocess
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--size", nargs="+", type=int, choices=(3, 4, 6, 8), default=[3, 4, 6, 8]
    )
    parser.add_argument("--seconds", type=int, default=10)
    parser.add_argument("--samples", type=int, default=30)
    parser.add_argument(
        "--mode", choices=("audio", "video", "one", "screen"), default="video"
    )
    parser.add_argument("--route", choices=("auto", "tcp", "turn"), default="auto")
    parser.add_argument(
        "--case", choices=("leave", "reconnect", "revoke", "outage"), default="revoke"
    )
    args = parser.parse_args()
    if args.samples < 1 or not 2 <= args.seconds <= 3600:
        parser.error("Choose at least one sample and 2–3600 seconds per room")
    with args.output.open("x") as output:
        # A partial series retains completed rows for diagnosis. Append the
        # final bracket only after every requested profile has succeeded.
        output.write("[\n")
        separator = ""
        script = Path(__file__).with_name("benchmark.mjs")
        # A reconnect exercises only the first endpoint. One camera or a
        # shared screen yields video measurements on n - 1 receivers.
        repeats = {}
        for n in args.size:
            participants = n - int(args.mode in {"one", "screen"})
            if args.case == "reconnect":
                participants = 1
            repeats[n] = math.ceil(args.samples / participants)
        for index in range(max(repeats.values())):
            for n in sorted(repeats, reverse=bool(index % 2)):
                if index >= repeats[n]:
                    continue
                print(f"{n} × {args.mode} ({index + 1}/{repeats[n]})", flush=True)
                row = subprocess.check_output(
                    [
                        "node",
                        str(script),
                        str(n),
                        str(args.seconds),
                        args.mode,
                        args.case,
                        args.route,
                    ],
                    timeout=args.seconds + 110,
                )
                output.write(separator)
                json.dump(
                    json.loads(row), output, separators=(",", ":"), allow_nan=False
                )
                output.flush()
                separator = ",\n"
        output.write("\n]\n")


if __name__ == "__main__":
    main()

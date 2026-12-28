"""Measure CPU including Docker health checks over a quiet interval (cgroup v2)."""

import argparse
import subprocess
import time
from pathlib import Path

COMPOSE = Path(__file__).resolve().parents[2] / "backend" / "compose.yaml"


def containers():
    rows = subprocess.check_output(
        [
            "docker",
            "compose",
            "-f",
            str(COMPOSE),
            "ps",
            "--status",
            "running",
            "--format",
            "{{.Name}} {{.ID}}",
        ],
        text=True,
    )
    return sorted(line.split() for line in rows.splitlines())


def snapshot(running):
    samples = {}
    for name, container in running:
        # Two short reads per container, including CPU from already exited probes.
        result = subprocess.run(
            [
                "docker",
                "exec",
                container,
                "cat",
                "/proc/self/cgroup",
                "/sys/fs/cgroup/cpu.stat",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        lines = result.stdout.splitlines()
        if result.returncode or not lines or lines[0] != "0::/":
            continue
        for line in lines[1:]:
            if line.startswith("usage_usec "):
                samples[name] = time.monotonic(), int(line.split()[1])
                break
    return samples


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=90)
    args = parser.parse_args()
    if args.seconds < 1:
        parser.error("--seconds must be positive")
    running = containers()
    if not running:
        raise SystemExit("Нет запущенных контейнеров SimpleChat.")
    before = snapshot(running)
    if not before:
        raise SystemExit("Для замера нужны cgroup v2 и cat в контейнерах.")
    print(f"Замер за {args.seconds} с. 100% соответствует одному ядру.", flush=True)
    time.sleep(args.seconds)
    after = snapshot(running)
    if containers() != running:
        raise SystemExit("Состав контейнеров изменился. Повторите замер.")
    total = 0.0
    for name, _ in running:
        if name not in before or name not in after or after[name][1] < before[name][1]:
            print(f"{name:<36} нет данных")
            continue
        start, cpu = before[name]
        end, last = after[name]
        percent = (last - cpu) / (end - start) / 10_000
        print(f"{name:<36} {percent:7.2f}%")
        total += percent
    print(f"{'Всего по измеренным контейнерам':<36} {total:7.2f}%")


if __name__ == "__main__":
    main()

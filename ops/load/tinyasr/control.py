"""Pi host controller. Run only from a new pilot directory (see README)."""

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path


def state():
    ids = subprocess.check_output(
        ["docker", "ps", "-q", "--filter", "name=^/simplechat-"], text=True, timeout=10
    ).split()
    if not ids:
        raise RuntimeError("Reference application not found")
    fmt = '{{.Id}} {{.RestartCount}} {{.State.Running}} {{with index .State "Health"}}{{.Status}}{{else}}none{{end}}'
    rows = subprocess.check_output(
        ["docker", "inspect", "--format", fmt, *ids], text=True, timeout=15
    ).splitlines()
    if any(row.split()[2:] not in (["true", "healthy"], ["true", "none"]) for row in rows):
        raise RuntimeError("Unhealthy reference application")
    return sorted(rows)


def resources():
    temp = int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000
    freq = int(Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq").read_text()) / 1000
    mem = next(
        int(line.split()[1]) // 1024
        for line in Path("/proc/meminfo").read_text().splitlines()
        if line.startswith("MemAvailable:")
    )
    swap = [
        int(x.split()[1])
        for x in Path("/proc/vmstat").read_text().splitlines()
        if x.startswith("pswp")
    ]
    return temp, freq, mem, swap


def run():
    path = Path(__file__).resolve().parent
    if path.name != "pilot" or not (path / "tinyasr-generic").is_file():
        raise RuntimeError("Mount a dedicated pilot directory only")
    name = "sc-asr-" + uuid.uuid4().hex[:12]
    command = [
        "docker",
        "run",
        "-i",
        "--rm",
        "--pull=never",
        "--name",
        name,
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit=64",
        "--tmpfs",
        "/tmp:rw,size=64m,noexec,nosuid,nodev",
        "-v",
        f"{path}:/pilot:ro,Z",
        "-w",
        "/pilot",
        "--entrypoint",
        "python3",
        "simplechat-backend:local",
        "-u",
        "measure.py",
        *sys.argv[1:],
    ]
    if sys.argv[1] == "busy":
        # The paired test uses its own host_guard and closes stdin to stop.
        command.insert(2, "--init")
        os.execvp("docker", command)
    before = state()
    first = resources()
    samples = [first]
    if first[0] >= 75 or first[2] < 512:
        raise RuntimeError("Insufficient host resources")
    proc = subprocess.Popen(command, stdin=subprocess.DEVNULL)
    try:
        until = time.monotonic() + 1200
        while proc.poll() is None:
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            current = resources()
            samples.append(current)
            if (
                current[0] >= 75
                or current[2] < 512
                or time.monotonic() > until
                or any(b - a > 256 for a, b in zip(first[3], current[3]))
                or (len(samples) % 10 == 0 and state() != before)
            ):
                raise RuntimeError("Host safety threshold exceeded")
        if proc.returncode or state() != before:
            raise RuntimeError(f"Check pilot exit {proc.returncode} or application state")
    finally:
        if proc.poll() is None:
            subprocess.run(["docker", "stop", "-t", "2", name], timeout=20, check=False)
            proc.wait(timeout=20)
    print(
        json.dumps(
            {
                "reference_unchanged": len(before),
                "temperature_max_c": max(x[0] for x in samples),
                "min_mem_mib": min(x[2] for x in samples),
                "cpu_mhz": sorted({x[1] for x in samples}),
                "swap_pages": [b - a for a, b in zip(first[3], samples[-1][3])],
            }
        ),
        flush=True,
    )


if __name__ == "__main__":
    run()

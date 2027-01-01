"""Compare 5 messages/s on the same 102 WSS clients with and without local ASR.

Run on the Mac with the same --ssh, --root, --python and --output-dir as
presence_pilot.py. On the Pi, put pilot/control.py next to the checkout.
"""

import argparse
import asyncio
import json
import math
import os
import signal
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from time import monotonic_ns

CONTROL = Path(__file__).resolve().parents[4] / "pilot" / "control.py"


def status(line):
    # Neither subprocess output nor recognition results belong in the report.
    try:
        message = json.loads(line)
    except ValueError:
        raise RuntimeError("Invalid ASR status") from None
    if not isinstance(message, dict):
        raise TypeError("Invalid ASR status")
    return message


async def completions(stream, jobs):
    async for line in stream:
        end = monotonic_ns() // 1000
        message = status(line)
        seconds = message.get("seconds")
        if (
            message.get("ok") is not True
            or type(seconds) not in (int, float)
            or not math.isfinite(seconds)
            or seconds <= 0
        ):
            raise RuntimeError("ASR job failed")
        jobs.append((end, seconds))


@asynccontextmanager
async def busy():
    process = await asyncio.create_subprocess_exec(
        "python3",
        CONTROL,
        "busy",
        "--threads",
        "1",
        cwd=CONTROL.parent,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    jobs = []
    reader = None
    try:
        async with asyncio.timeout(60):
            if status(await process.stdout.readline()).get("ready") is not True:
                raise RuntimeError("ASR did not become ready")
        reader = asyncio.create_task(completions(process.stdout, jobs))
        yield jobs
        if reader.done() or process.returncode is not None:
            raise RuntimeError("ASR stopped before the end of the window")
        process.stdin.close()
        async with asyncio.timeout(60):
            await reader
            if await process.wait() != 0:
                raise RuntimeError("ASR shutdown failed")
    finally:
        process.stdin.close()
        if process.returncode is None:
            # A host guard abort also stops the in-flight transcription.
            try:
                os.killpg(process.pid, signal.SIGTERM)
                async with asyncio.timeout(5):
                    await process.wait()
            except TimeoutError:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await process.wait()
        if reader is not None:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)


def overlap(jobs, bounds, clock):
    # Generator bounds use the Mac's monotonic clock. Job ends are the Pi's
    # receipt times, so intersections are estimates, including pipe latency.
    start, stop = (t + clock["offset_us"] for t in bounds)
    intersect = [
        (end, seconds) for end, seconds in jobs if end > start and end - seconds * 1e6 < stop
    ]
    if not intersect:
        raise RuntimeError("No successful ASR job overlapped the window")
    return {
        "threads": 1,
        "jobs_total": len(jobs),
        "jobs_overlapping": len(intersect),
        "completed_in_window": sum(end <= stop for end, _ in intersect),
        "overlapping_job_seconds": [seconds for _, seconds in intersect],
    }


async def paired(window, report):
    if report["connections"] != 102:
        raise ValueError("ASR comparison requires 102 WSS clients")
    await window("connect", "connect", 45)
    # Cover a full period of the 60 s Presence refresh in every window.
    await window("stable", "stable", 60)
    for name in ("A1", "B1", "B2", "A2"):
        if name.startswith("B"):
            async with busy() as jobs:
                result = await window(name, "mixed", 60, rate=5)
            result["asr"] = overlap(jobs, result["bounds"], report["clock"])
        else:
            result = await window(name, "mixed", 60, rate=5)
            result["asr"] = None
        for op in ("list", "history"):
            if result["operations"].get(op, {}).get("200") != 60:
                result["errors"]["incomplete_" + op] = 1


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from presence_pilot import run

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ssh", required=True)
    parser.add_argument("--root", required=True)
    parser.add_argument("--python", default="backend/.venv/bin/python")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--offline-arm64", action="store_true")
    parser.set_defaults(series=["asr"], block=1, connections=102, record_errors=False)
    sys.exit(run(parser.parse_args()))

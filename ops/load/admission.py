"""Count actual send admission decisions in disposable Chat workers.

Each event loop is the only writer to its 24-byte mapping. Collect snapshots
outside the load window, without per-request file I/O, timers or trace IDs.
"""

import json
import mmap
import os
import struct
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

_FIELDS = ("admitted", "waited", "rejected")
_FORMAT = struct.Struct("=QQQ")
_PREFIX = "simplechat-admission-"
_DIR = Path("/dev/shm")


def _allocate(directory):
    # A new filename on every startup makes a restart visible even with PID reuse.
    fd, _ = tempfile.mkstemp(dir=directory, prefix=_PREFIX)
    try:
        os.ftruncate(fd, _FORMAT.size)
        return memoryview(mmap.mmap(fd, _FORMAT.size)).cast("Q")
    finally:
        os.close(fd)


def _read(directory):
    return {path.name: _FORMAT.unpack(path.read_bytes()) for path in directory.glob(_PREFIX + "*")}


def _meter(admission, stats):
    from simplechat.shared.errors import AppError

    enter = asynccontextmanager(admission.enter)

    class MeasuredAdmission(admission):
        def __init__(self, concurrency):
            super().__init__(concurrency)
            acquire = self.slots.acquire

            async def measured_acquire():
                # No await before acquire. A full queue rejected at the door
                # never reaches this point, a later timeout counts as waited.
                if self.slots.locked():
                    stats[1] += 1
                return await acquire()

            self.slots.acquire = measured_acquire

        async def enter(self):
            admitted = False
            try:
                async with enter(self):
                    stats[0] += 1
                    admitted = True
                    yield
            except AppError:
                if not admitted:
                    stats[2] += 1
                raise

    return MeasuredAdmission


def create_service():
    from simplechat import main

    main.SendAdmission = _meter(main.SendAdmission, _allocate(_DIR))
    return main.create_service()


async def counters(stack):
    if not stack.send_concurrency:
        return {}
    data = json.loads(
        await stack.compose("exec", "-T", "chat", "python", "-S", "/app/admission.py")
    )
    if len(data) != stack.chat_workers:
        raise RuntimeError("Missing or restarted Chat admission worker")
    return data


async def capture(stack, diagnostics=False):
    # The Python profiler replaces the admission observer in diagnostic runs.
    # In a regular Go run, also monitor Chat to catch accidental dual routing.
    python = {} if diagnostics else await counters(stack)
    if stack.write_mode == "off":
        return python, None
    go = json.loads(
        await stack.compose(
            "exec",
            "-T",
            "chat-write",
            "wget",
            "-qO-",
            "-T",
            "5",
            "http://127.0.0.1:8000/internal/admission",
        )
    )
    if not go.get("instance"):
        raise RuntimeError("Missing Chat Write process identifier")
    return python, go


def measurement(start, end):
    before, initial = start
    after, final = end
    py = delta(before, after)
    if initial is None and final is None:
        return py
    if not initial or not final or initial["instance"] != final["instance"]:
        raise RuntimeError("Chat Write restarted during the window")
    if py and (py["admitted"] or py["rejected"]):
        raise RuntimeError("POST reached Python while Chat Write owned sending")

    def counts(values):
        return {"chat-write": [values[key] for key in _FIELDS]}

    go = delta(counts(initial), counts(final))
    if "actions" in initial:
        go["actions"] = final["actions"] - initial["actions"]
        if go["actions"] < 0:
            raise RuntimeError("Chat Write action counter reset")
    if initial.get("timings_us") is not None:
        timings = {
            key: final["timings_us"][key] - value for key, value in initial["timings_us"].items()
        }
        if any(value < 0 for value in timings.values()):
            raise RuntimeError("Chat Write timings reset")
        go["timings_us"] = timings
    return go


def delta(before, after):
    if before.keys() != after.keys():
        raise RuntimeError("Chat admission workers changed during the window")
    if not before:
        return {}
    workers = []
    for key in sorted(before):
        worker = {
            field: end - start
            for field, start, end in zip(_FIELDS, before[key], after[key], strict=True)
        }
        if min(worker.values()) < 0:
            raise RuntimeError("Chat admission counters reset during the window")
        workers.append(worker)
    totals = {field: sum(row[field] for row in workers) for field in _FIELDS}
    return {**totals, "workers": workers}


if __name__ == "__main__":
    print(json.dumps(_read(_DIR)))

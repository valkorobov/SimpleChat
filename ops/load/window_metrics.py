"""Measure the offered load and its response/queue tails on the same CPU counters."""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from time import perf_counter as clock
from time import process_time

from read_metrics import cpu_metrics


def pressure():
    # Linux PSI reports cumulative microseconds with tasks stalled.
    result = {}
    for kind in ("cpu", "io"):
        try:
            lines = (Path("/proc/pressure") / kind).read_text().splitlines()
        except OSError:
            continue
        for line in lines:
            name, *values = line.split()
            fields = dict(v.split("=", 1) for v in values)
            if name == "some" and "total" in fields:
                result[kind] = int(fields["total"])
    return result


class Timeline:
    def __init__(self, snapshot, baseline, *, sample_memory=False):
        self.snapshot = snapshot
        self.baseline = baseline
        self.sample_memory = sample_memory
        self.begin = clock()
        self.process = process_time()

    def elapsed(self, current):
        cpu = cpu_metrics(self.baseline, current, 0)
        del cpu["seconds_per_gib"]
        cpu["generator_seconds"] = round(process_time() - self.process, 6)
        return {"seconds": round(clock() - self.begin, 3), "cpu": cpu}

    async def sample(self):
        return self.elapsed((await self.snapshot(cpu_only=True))[0])

    async def idle(self, seconds):
        if self.sample_memory:
            for offset in range(10, seconds, 10):
                await asyncio.sleep(max(0, self.begin + offset - clock()))
                await self.sample()
        await asyncio.sleep(max(0, self.begin + seconds - clock()))

    @asynccontextmanager
    async def during(self, result, queues, *, detailed=False):
        # Keep the one-shot memory observers open until the last response.
        # The extra CPU-only samples record how much the system did by the
        # original deadline, even when waiting for responses takes longer.
        async def boundaries():
            seconds = result["scheduled"] // result["rate"]
            previous = {}
            stalls = pressure() if detailed else {}
            step = 1 if detailed else 10 if self.sample_memory else 60
            for offset in (*range(step, seconds, step), seconds):
                await asyncio.sleep(max(0, self.begin + offset - clock()))
                row = await self.sample()
                if detailed:
                    usage = row["cpu"]["seconds"]
                    current = pressure()
                    result.setdefault("intervals", []).append(
                        {
                            "end_s": row["seconds"],
                            "cpu_s": {
                                k: round(v - previous.get(k, 0), 6) for k, v in usage.items()
                            },
                            "pressure_us": {
                                k: current[k] - stalls[k] for k in current.keys() & stalls.keys()
                            },
                        }
                    )
                    previous, stalls = usage, current
                if offset % 60 and offset != seconds:
                    continue
                row.update(await queues())
                result.setdefault("offered", []).append(row | {"deadline_s": offset})

        async with asyncio.TaskGroup() as jobs:
            if "scheduled" in result:
                jobs.create_task(boundaries())
            yield self

"""Measure the offered load and its response/queue tails on the same CPU counters."""

import asyncio
from contextlib import asynccontextmanager
from time import perf_counter as clock
from time import process_time

from read_metrics import cpu_metrics


class Timeline:
    def __init__(self, snapshot, baseline):
        self.snapshot = snapshot
        self.baseline = baseline
        self.begin = clock()
        self.process = process_time()

    def elapsed(self, current):
        cpu = cpu_metrics(self.baseline, current, 0)
        del cpu["seconds_per_gib"]
        cpu["generator_seconds"] = round(process_time() - self.process, 6)
        return {"seconds": round(clock() - self.begin, 3), "cpu": cpu}

    async def sample(self):
        return self.elapsed((await self.snapshot(cpu_only=True))[0])

    @asynccontextmanager
    async def during(self, result, queues):
        # Keep the one-shot memory observers open until the last response.
        # The extra CPU-only samples record how much the system did by the
        # original deadline, even when waiting for responses takes longer.
        async def boundaries():
            seconds = result["scheduled"] // result["rate"]
            for offset in (*range(60, seconds, 60), seconds):
                await asyncio.sleep(max(0, self.begin + offset - clock()))
                row = await self.sample()
                row.update(await queues())
                result.setdefault("offered", []).append(row | {"deadline_s": offset})

        async with asyncio.TaskGroup() as jobs:
            if "scheduled" in result:
                jobs.create_task(boundaries())
            yield self

"""Preparation shared by both access routes. No pacing during measured traffic."""

import asyncio
import resource
from contextlib import asynccontextmanager
from time import monotonic, process_time

import host_guard
import io_guard

BATCH_SIZE = 500
ROWS_PER_SECOND = 1000
RUN_BUDGET = 1800
CLEANUP_BUDGET = 120
BACKGROUND_SECONDS = 60
PROFILE = {
    "accounts": 1000,
    "profiles": 1000,
    "sessions": 300,
    "chats": 250,
    "memberships": 698,
    "messages": 100199,
    "events": 100199,
    "empty_direct": 50,
    "populated_direct": 199,
}


class Preparation:
    def __init__(self, report, *, batch_size=BATCH_SIZE, rate=ROWS_PER_SECOND, preflight=False):
        if not (1 <= batch_size <= 2000 and 1 <= rate <= 5000):
            raise ValueError("Invalid history batch size or rate")
        self.report = report
        self.batch_size = batch_size
        self.rows_per_second = rate
        self.preflight = preflight
        self.started = monotonic()
        self.current = "preflight"
        self.observer = self.stack = None
        self.data = report["preparation"] = {
            "config": {
                "version": 1,
                "batch_size": batch_size,
                "rows_per_second": rate,
                "profile": PROFILE.copy(),
                "io": io_guard.POLICY.copy(),
                "health_interval_s": host_guard.HEALTH_INTERVAL,
                "health_timeout_s": host_guard.HEALTH_TIMEOUT,
            }
        }
        self.stage(self.current)

    def stage(self, name):
        if self.observer:
            try:
                self.observer.stage(name)
            except io_guard.SafetyStop as exc:
                raise self._stop(exc) from exc
        self.current = self.report["stage"] = name

    def _stop(self, exc):
        return host_guard.safety_stop(self.stack, exc.reason, "I/O safety stop")

    async def before_batch(self):
        if self.observer is None:
            return 1.0  # Local fixture verification, without Linux host counters.
        try:
            return await self.observer.before_batch()
        except io_guard.SafetyStop as exc:
            raise self._stop(exc) from exc

    async def settle(self, name, seconds=io_guard.POLICY["settle_s"]):
        self.stage(name)
        try:
            await self.observer.settle(seconds=seconds)
        except io_guard.SafetyStop as exc:
            raise self._stop(exc) from exc

    @asynccontextmanager
    async def monitor(self, stack):
        self.stack = stack
        meta = stack.storage_meta
        devices = sorted({meta[k]["physical"] for k in ("docker", "volumes")})
        try:
            self.observer = io_guard.Observer(devices, meta.setdefault("io", {}))
        except io_guard.SafetyStop as exc:
            raise self._stop(exc) from exc

        async def watch():
            try:
                await self.observer.run()
            except io_guard.SafetyStop as exc:
                raise self._stop(exc) from exc

        if self.preflight:
            cpu = process_time()
            children = resource.getrusage(resource.RUSAGE_CHILDREN)
        try:
            async with asyncio.TaskGroup() as jobs:
                observer = jobs.create_task(watch())
                try:
                    if self.preflight:
                        self.stage("background")
                        await self.observer.background(BACKGROUND_SECONDS)
                    else:
                        await self.settle("before_build")
                    yield
                finally:
                    observer.cancel()
        finally:
            if self.preflight:
                end = resource.getrusage(resource.RUSAGE_CHILDREN)
                self.data["observer_cpu_s"] = {
                    "coordinator": round(process_time() - cpu, 4),
                    "children": round(
                        end.ru_utime + end.ru_stime - children.ru_utime - children.ru_stime, 4
                    ),
                }
            self.observer.finish()
            self.observer = None

    async def require_time(self, identity, minimum):
        checked_at = monotonic()
        ttl = await identity.fetchval(
            "SELECT extract(epoch FROM min(access_expires_at)-now()) FROM sessions"
        )
        self.expires = checked_at + float(ttl) if ttl is not None else None
        self.check_budget(minimum)

    def check_budget(self, minimum):
        # Deduct time spent on earlier windows and draining without polling SQL.
        now = monotonic()
        remaining = RUN_BUDGET - (now - self.started)
        ttl = self.expires - now if self.expires is not None else None
        self.data["budget"] = {
            "session_s": int(ttl) if ttl is not None else None,
            "remaining_s": int(remaining),
            "required_s": minimum,
        }
        if ttl is None or ttl < minimum or remaining < minimum + CLEANUP_BUDGET:
            raise RuntimeError("Insufficient session lifetime or pilot time remaining")

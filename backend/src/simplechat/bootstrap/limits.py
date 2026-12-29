"""Small, process-local admission limits for the prototype's public HTTP surface."""

import asyncio
import os
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from hashlib import blake2s
from math import ceil
from time import monotonic
from uuid import UUID

from simplechat.shared.errors import AppError

LOOKUP_PREFIX = "/v1/profiles/by-username/"


class RateLimited(AppError):
    def __init__(self, retry_after: int) -> None:
        super().__init__("rate_limited", 429)
        self.retry_after = retry_after


class SendAdmission:
    """Bound simultaneous sends before opening a session RPC or a DB transaction."""

    def __init__(self, concurrency: int) -> None:
        self.slots = asyncio.BoundedSemaphore(concurrency)
        self.waiting = 0

    async def enter(self) -> AsyncIterator[None]:
        # A burst can outlive the sender. Limit both the number of waiting
        # requests and their age, and never retry or abort an admitted write.
        if self.waiting >= 128:
            raise AppError("service_unavailable", 503)
        self.waiting += 1
        try:
            async with asyncio.timeout(10):
                await self.slots.acquire()
        except TimeoutError:
            raise AppError("service_unavailable", 503) from None
        finally:
            self.waiting -= 1
        try:
            yield
        finally:
            self.slots.release()


def _per_minute(name: str, default: int) -> int:
    key = f"SIMPLECHAT_{name}_PER_MINUTE"
    value = int(os.environ.get(key, default))
    if not 1 <= value <= 100_000:
        raise ValueError(f"{key} must be between 1 and 100000")
    return value


class BucketSet:
    """One event loop, no awaits during admission. Entries refill completely in 60s."""

    def __init__(self, rate: int, clock: Callable[[], float], capacity: int = 2048) -> None:
        self.rate = rate
        self.clock = clock
        self.capacity = capacity
        self.entries: OrderedDict[bytes, tuple[float, float]] = OrderedDict()

    def charge(self, key: bytes) -> None:
        now = self.clock()
        remaining, last = self.entries.pop(key, (float(self.rate), now))
        available = min(float(self.rate), remaining + (now - last) * self.rate / 60)
        if available < 1:
            self.entries[key] = (available, now)
            raise RateLimited(ceil((1 - available) * 60 / self.rate))
        if len(self.entries) >= self.capacity:
            self.entries.popitem(last=False)
        self.entries[key] = (available - 1, now)


class RequestLimits:
    def __init__(
        self,
        clock: Callable[[], float] = monotonic,
        *,
        failure_threshold: int = 5,
        social_limit: int = 3,
    ) -> None:
        self.clock = clock
        self.failure_threshold = failure_threshold
        self.social_limit = social_limit
        self.errors: OrderedDict[bytes, list[float]] = OrderedDict()
        self.social: OrderedDict[bytes, list[float]] = OrderedDict()
        self.approvals = BucketSet(_per_minute("APPROVAL", 180), clock)
        self.logins = BucketSet(_per_minute("LOGIN", 30), clock)
        self.factors = BucketSet(_per_minute("FACTOR", 40), clock)
        self.registrations = BucketSet(_per_minute("REGISTRATION", 20), clock)
        self.lookups = BucketSet(_per_minute("LOOKUP", 240), clock)
        self.account_lookups = BucketSet(_per_minute("ACCOUNT_LOOKUP", 30), clock)

    def _recent(
        self, history: OrderedDict[bytes, list[float]], value: str, window: int, limit: int
    ) -> list[float]:
        key = blake2s(value.encode(), digest_size=16).digest()
        now = self.clock()
        samples = [t for t in history.pop(key, []) if now - t < window][-limit:]
        if len(history) >= 2048:
            history.popitem(last=False)
        history[key] = samples
        return samples

    async def failed(self, login: str) -> None:
        # Apply the same delay for unknown names and invalid factors. Never hold a DB lock.
        attempts = self._recent(self.errors, login.lower(), 600, self.failure_threshold + 3)
        attempts.append(self.clock())
        if len(attempts) >= self.failure_threshold:
            await asyncio.sleep(min(2, 0.25 * 2 ** (len(attempts) - self.failure_threshold)))

    async def check_social(self, host: str) -> None:
        requests = self._recent(self.social, host, 3600, self.social_limit)
        slow = len(requests) >= self.social_limit
        requests.append(self.clock())
        if slow:
            await asyncio.sleep(1)

    def check_peer(self, method: str, path: str, host: str) -> None:
        # Use the ASGI peer only. The local Caddy proxy shares one coarse budget.
        # Neither forwarded headers, request bodies nor searched names become keys.
        if method == "POST" and path == "/v1/sessions":
            buckets = self.logins
        elif method == "POST" and path.startswith("/v1/approvals/"):
            buckets = self.approvals
        elif method == "POST" and path.startswith(
            ("/v1/recovery/", "/v1/factors/", "/v1/passkeys/")
        ):
            buckets = self.factors
        elif method == "POST" and path == "/v1/registrations":
            buckets = self.registrations
        elif method == "GET" and path.startswith(LOOKUP_PREFIX):
            buckets = self.lookups
        else:
            return
        buckets.charge(blake2s(host.encode(), digest_size=16).digest())

    def check_account(self, path: str, account_id: UUID) -> None:
        if path.startswith(LOOKUP_PREFIX):
            self.account_lookups.charge(account_id.bytes)

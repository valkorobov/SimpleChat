"""Small, process-local admission limits for the prototype's public HTTP surface."""

import os
from collections import OrderedDict
from collections.abc import Callable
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
    def __init__(self, clock: Callable[[], float] = monotonic) -> None:
        self.logins = BucketSet(_per_minute("LOGIN", 30), clock)
        self.factors = BucketSet(_per_minute("FACTOR", 40), clock)
        self.registrations = BucketSet(_per_minute("REGISTRATION", 20), clock)
        self.lookups = BucketSet(_per_minute("LOOKUP", 240), clock)
        self.account_lookups = BucketSet(_per_minute("ACCOUNT_LOOKUP", 30), clock)

    def check_peer(self, method: str, path: str, host: str) -> None:
        # Use the ASGI peer only. The local Caddy proxy shares one coarse budget.
        # Neither forwarded headers, request bodies nor searched names become keys.
        if method == "POST" and path == "/v1/sessions":
            buckets = self.logins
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

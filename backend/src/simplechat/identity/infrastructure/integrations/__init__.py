import asyncio
import hashlib
import os
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import cache
from secrets import token_urlsafe
from threading import BoundedSemaphore

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError

from simplechat.shared.errors import AppError


class _PasswordPool:
    """Cap CPU and memory even when HTTP clients disconnect during a hash."""

    def __init__(self, workers: int) -> None:
        if not 1 <= workers <= 16:
            raise ValueError("SIMPLECHAT_ARGON2_WORKERS must be between 1 and 16")
        self.executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="argon2")
        self.slots = BoundedSemaphore(workers * 4)

    async def run[T](self, work: Callable[[], T]) -> T:
        if not self.slots.acquire(blocking=False):
            raise AppError("rate_limited", 429)
        try:
            future = self.executor.submit(work)
        except RuntimeError:
            self.slots.release()
            raise
        # The underlying thread may outlive the waiting request.
        future.add_done_callback(lambda _: self.slots.release())
        return await asyncio.shield(asyncio.wrap_future(future))


_POOL = _PasswordPool(int(os.getenv("SIMPLECHAT_ARGON2_WORKERS", "2")))


@cache
def _dummy_hash() -> str:
    return PasswordHasher(type=Type.ID).hash(token_urlsafe(32))


class Argon2Passwords:
    """Perform the same expensive check even when a login does not exist."""

    def __init__(self) -> None:
        self._hasher = PasswordHasher(type=Type.ID)

    async def hash(self, password: str) -> str:
        return await _POOL.run(lambda: self._hasher.hash(password))

    async def verify(self, password: str, password_hash: str | None) -> bool:
        def check() -> bool:
            dummy = _dummy_hash()
            try:
                valid = self._hasher.verify(password_hash or dummy, password)
            except (InvalidHashError, VerificationError):
                return False
            return password_hash is not None and valid

        return await _POOL.run(check)


class InviteSecrets:
    def generate(self) -> str:
        return token_urlsafe(32)

    def digest(self, code: str) -> bytes:
        return hashlib.sha256(code.encode("utf-8")).digest()

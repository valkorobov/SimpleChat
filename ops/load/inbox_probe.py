"""Entrypoint used only in the two disposable containers with --diagnostics."""

from time import monotonic
from unittest.mock import patch

from httpcore._async.connection_pool import AsyncPoolRequest

# The pinned httpcore exposes network trace events but no pool wait event.
# Keep this dependency on its internals out of the application and its image.
_acquire = AsyncPoolRequest.wait_for_connection


async def acquire(self, timeout=None):  # noqa: ASYNC109 - match httpcore's keyword argument
    trace = self.request.extensions.get("trace")
    if self.connection is not None or trace is None:
        return await _acquire(self, timeout)
    start = monotonic()
    try:
        return await _acquire(self, timeout)
    finally:
        # Includes scheduling until this coroutine resumes, also on cancellation.
        await trace("pool.wait", {"seconds": monotonic() - start})


if __name__ == "__main__":
    import uvicorn

    with patch.object(AsyncPoolRequest, "wait_for_connection", acquire):
        uvicorn.run(
            "simplechat.main:create_service",
            factory=True,
            host="0.0.0.0",
            port=8000,
            access_log=False,
        )

"""Realtime advertises Calls capabilities without a network hop on the chat socket."""

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from time import monotonic
from typing import TYPE_CHECKING, Literal
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict

from simplechat.shared import telemetry

if TYPE_CHECKING:
    from simplechat.calls.infrastructure.config import CallPilot

REFRESH_SECONDS = 5
MAX_AGE_SECONDS = 15


class CallHealth(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    service: Literal["calls"]
    audio: bool
    video: bool


class Availability:
    def __init__(self, pilot: "CallPilot") -> None:
        self.pilot = pilot
        self.snapshot: CallHealth | None = None
        self.valid_until = 0.0

    def supports(self, account: UUID) -> bool:
        return bool(
            self.snapshot
            and self.snapshot.audio
            and monotonic() < self.valid_until
            and self.pilot.supports(account)
        )

    def supports_video(self, account: UUID) -> bool:
        return bool(
            self.supports(account)
            and self.snapshot
            and self.snapshot.video
            and self.pilot.supports_video(account)
        )

    async def refresh(self, client: httpx.AsyncClient) -> None:
        try:
            async with asyncio.timeout(1):
                url = os.getenv("SIMPLECHAT_CALLS_URL", "http://calls:8000")
                response = await client.get(url + "/health")
                response.raise_for_status()
                snapshot = CallHealth.model_validate_json(response.content)
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError) as exc:
            # Keep the last known state only for the bounded grace period.
            telemetry.failure("calls.health", exc)
            return
        self.snapshot = snapshot
        self.valid_until = monotonic() + MAX_AGE_SECONDS

    async def _poll(self) -> None:
        # Never pass the shared Realtime RPC credential to Calls.
        async with httpx.AsyncClient(trust_env=False, timeout=1) as client:
            while True:
                await self.refresh(client)
                await asyncio.sleep(REFRESH_SECONDS)

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        if not self.pilot.enabled:
            yield
            return
        async with asyncio.TaskGroup() as tasks:
            poll = tasks.create_task(self._poll())
            try:
                yield
            finally:
                poll.cancel()

"""Calls capabilities reported by the health endpoint to Realtime."""

from typing import Literal

from pydantic import BaseModel, ConfigDict


class CallHealth(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    service: Literal["calls"]
    audio: bool
    video: bool

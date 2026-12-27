"""Non-renewable registration slots. Expired reservations are never carried forward."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID


@dataclass(frozen=True, slots=True)
class IssuancePolicy:
    enabled: bool
    version: int


@dataclass(frozen=True, slots=True)
class Reservation:
    places: int
    count: int
    next_expiry: datetime | None


@dataclass(frozen=True, slots=True)
class Grant:
    account_id: UUID
    enabled: bool
    quota: int
    used: int
    version: int

    def available(self, reserved: int) -> int:
        return self.quota - self.used - reserved if self.enabled else 0

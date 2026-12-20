from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from simplechat.shared.errors import AppError


@dataclass(slots=True)
class State:
    account_id: UUID
    version: int
    password_hash: str | None = field(repr=False)
    totp: bytes | None = field(repr=False)
    last_step: int | None
    approval: bool

    def accept_step(self, step: int) -> None:
        if self.last_step is not None and step <= self.last_step:
            raise AppError("totp_reused", 403)
        self.last_step = step

    def check_removal(self, key: "Key", keys: list["Key"]) -> None:
        if key.trusted:
            if self.approval and sum(k.trusted for k in keys) <= 1:
                raise AppError("last_device", 409)
        elif self.password_hash is None and sum(not k.trusted for k in keys) <= 1:
            raise AppError("last_passkey", 409)


@dataclass(frozen=True, slots=True)
class Proof:
    password: str | None = field(default=None, repr=False)
    totp: str | None = field(default=None, repr=False)
    challenge_id: UUID | None = None
    credential: dict[str, Any] | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class Options:
    challenge_id: UUID
    options: dict[str, Any]


@dataclass(frozen=True, slots=True)
class KeyInfo:
    id: UUID
    name: str
    trusted: bool
    created_at: datetime
    last_used_at: datetime | None


@dataclass(frozen=True, slots=True)
class Key(KeyInfo):
    account_id: UUID
    credential_id: bytes
    public_key: bytes
    counter: int


@dataclass(frozen=True, slots=True)
class Challenge:
    id: UUID
    action: str
    target: UUID | None
    account_id: UUID | None
    session_id: UUID | None
    version: int | None
    expires_at: datetime
    data: bytes = field(repr=False)

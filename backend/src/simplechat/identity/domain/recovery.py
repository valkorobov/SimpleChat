"""Recovery grants never represent an authenticated chat session."""

import base64
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any, Literal
from uuid import UUID

type Method = Literal["code", "device", "contacts"]
type Purpose = Literal["full", "totp"]
REQUEST_LIFETIME = timedelta(days=7)
SETUP_LIFETIME = timedelta(minutes=15)
DELAY = timedelta(hours=24)


def digest(value: str) -> bytes:
    return sha256(value.encode()).digest()


def code_digest(value: str) -> bytes:
    return digest(value.replace("-", "").strip().upper())


def generate_codes() -> list[str]:
    result = []
    for _ in range(10):
        raw = base64.b32encode(secrets.token_bytes(15)).decode()
        result.append("-".join(raw[i : i + 6] for i in range(0, len(raw), 6)))
    return result


def phrase() -> str:
    words = "янтарь город дерево озеро солнце волна остров поле путник облако яблоко утро парус луна ветер река".split()
    return (
        " ".join(secrets.choice(words) for _ in range(4))
        + " "
        + str(secrets.randbelow(9000) + 1000)
    )


@dataclass
class Recovery:
    request_id: UUID
    account_id: UUID
    version: int
    purpose: Purpose
    method: Method
    phrase: str
    public_key: bytes
    created_at: datetime
    expires_at: datetime
    contacts: list[UUID] = field(default_factory=list)
    voters: list[UUID] = field(default_factory=list)
    ready_at: datetime | None = None
    session_hash: bytes | None = None
    session_until: datetime | None = None
    totp: bytes | None = None
    hashes: list[bytes] = field(default_factory=list)

    def active(self, now: datetime, version: int) -> bool:
        return (
            self.version == version
            and now < self.expires_at
            and (self.session_until is None or now < self.session_until)
        )

    def approved(self, now: datetime) -> bool:
        return (
            self.ready_at is not None
            and now >= self.ready_at
            and (self.method != "contacts" or len(self.voters) >= 2)
        )

    def vote(self, who: UUID, on: bool, now: datetime) -> None:
        if on and who not in self.voters:
            self.voters.append(who)
        if not on and who in self.voters:
            self.voters.remove(who)
        if len(self.voters) >= 2:
            if self.ready_at is None:
                self.ready_at = now + DELAY
        else:
            if self.ready_at and self.ready_at <= now:
                self.expires_at = now
            self.ready_at = None


@dataclass(frozen=True)
class Started:
    request_id: UUID
    phrase: str
    expires_at: datetime


@dataclass(frozen=True)
class Progress:
    approved: bool
    ready_at: datetime | None


@dataclass(frozen=True)
class Issued:
    batch_id: UUID
    codes: list[str]


@dataclass(frozen=True)
class Contact:
    account_id: UUID
    username: str
    display_name: str
    accepted: bool


@dataclass(frozen=True)
class Owner:
    account_id: UUID
    username: str
    display_name: str


@dataclass(frozen=True)
class RequestInfo:
    request_id: UUID
    owner: Owner
    method: Method
    purpose: Purpose
    phrase: str
    created_at: datetime
    expires_at: datetime
    ready_at: datetime | None
    voted: bool


@dataclass(frozen=True)
class Overview:
    remaining: int
    issued_at: datetime | None
    contacts: list[Contact]
    trusted_for: list[Contact]
    requests: list[RequestInfo]
    votes: list[RequestInfo]


@dataclass(frozen=True)
class Setup:
    session: str
    expires_at: datetime
    codes: list[str]
    totp_secret: str | None
    password_required: bool
    passkey_required: bool
    passkey_challenge_id: UUID | None
    passkey_options: dict[str, Any] | None

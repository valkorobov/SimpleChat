"""Private credentials, public names and the rules of invite redemption."""

import re
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

_NAME = re.compile(r"[A-Za-z0-9_]{4,32}")
MAX_INVITE_USES = 2_147_483_647
MAX_INVITE_DAYS = 365


class InvalidField(ValueError):
    """The error carries a field code only, never the submitted value."""


def normalize_login(login: str) -> str:
    if not _NAME.fullmatch(login):
        raise InvalidField("invalid_login")
    return login.lower()


def normalize_username(username: str) -> str:
    value = username.removeprefix("@")
    if not _NAME.fullmatch(value):
        raise InvalidField("invalid_username")
    return value.lower()


def normalize_display_name(display_name: str) -> str:
    value = display_name.strip()
    if not 1 <= len(value) <= 80 or any(
        ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF for char in value
    ):
        raise InvalidField("invalid_display_name")
    return value


def validate_password(password: str) -> None:
    if not 12 <= len(password) <= 128:
        raise InvalidField("invalid_password")


def validate_invite_limits(max_uses: int, ttl_days: int) -> None:
    if not 1 <= max_uses <= MAX_INVITE_USES:
        raise InvalidField("invalid_max_uses")
    if not 1 <= ttl_days <= MAX_INVITE_DAYS:
        raise InvalidField("invalid_ttl_days")


@dataclass(frozen=True, slots=True)
class Invitation:
    invite_id: UUID
    issuer_id: UUID
    created_at: datetime
    expires_at: datetime
    max_uses: int
    uses: int = 0
    revoked_at: datetime | None = None
    request_id: UUID | None = None

    def can_redeem(self, now: datetime) -> bool:
        return self.revoked_at is None and self.uses < self.max_uses and now < self.expires_at

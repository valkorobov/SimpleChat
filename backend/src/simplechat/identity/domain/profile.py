import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from simplechat.identity.domain import InvalidField


@dataclass(frozen=True, slots=True)
class ProfilePolicy:
    edit: bool = False
    rename: bool = False
    accounts: frozenset[UUID] = frozenset()

    @classmethod
    def load(cls) -> "ProfilePolicy":
        if os.getenv("SIMPLECHAT_PROFILE_EDIT") != "1":
            return cls()
        raw = os.getenv("SIMPLECHAT_PROFILE_EDIT_ACCOUNTS", "").strip()
        try:
            ids = frozenset(UUID(item.strip()) for item in raw.split(",")) if raw else frozenset()
        except ValueError:
            return cls()
        return cls(True, os.getenv("SIMPLECHAT_USERNAME_CHANGE") == "1", ids)

    def permits(self, actor: UUID) -> bool:
        return self.edit and (not self.accounts or actor in self.accounts)


def available_at(changed: datetime | None, now: datetime) -> datetime | None:
    if changed is None:
        return None
    release = changed + timedelta(days=7)
    return release if release > now else None


def normalize_bio(bio: str | None) -> str | None:
    if bio is None:
        return None
    value = bio.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(value) > 160 or any(
        (ord(c) < 32 and c != "\n") or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in value
    ):
        raise InvalidField("invalid_bio")
    return value or None

"""Public account contracts. Private logins and credentials never leave this boundary."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol
from uuid import UUID


@dataclass(frozen=True, slots=True)
class Profile:
    account_id: UUID
    username: str
    display_name: str


@dataclass(frozen=True, slots=True)
class PublishedProfile(Profile):
    """Only for synchronising the public directory with Identity."""

    profile_version: int


@dataclass(frozen=True, slots=True)
class IssuedInvite:
    invite_id: UUID
    code: str = field(repr=False)
    max_uses: int
    expires_at: datetime


class ProfileLookup(Protocol):
    """Batch read participating in the caller's existing transaction."""

    async def profiles(self, account_ids: set[UUID]) -> dict[UUID, Profile]: ...


class Accounts(Protocol):
    async def register(
        self, code: str, login: str, password: str, username: str, display_name: str
    ) -> Profile: ...

    async def bootstrap_admin(
        self, login: str, password: str, username: str, display_name: str
    ) -> Profile: ...


class ProfileReader(Protocol):
    async def find_profile(self, username: str) -> Profile: ...

    async def me(self, actor_id: UUID) -> Profile: ...


class ProfileService(ProfileReader, Protocol):
    async def issue_invite(
        self, actor_id: UUID, max_uses: int = 1, ttl_days: int = 7
    ) -> IssuedInvite: ...

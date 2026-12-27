"""Public account contracts. Private logins and credentials never leave this boundary."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol
from uuid import UUID

from simplechat.shared.errors import AppError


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
class PublicProfile(Profile):
    bio: str | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class OwnProfile(PublicProfile):
    profile_version: int
    can_edit_profile: bool
    can_change_username: bool
    username_change_available_at: datetime | None


class ProfileConflict(AppError):
    def __init__(self, profile: OwnProfile) -> None:
        super().__init__("profile_conflict", 409)
        self.profile = profile


class UsernameCooldown(AppError):
    def __init__(self, available_at: datetime) -> None:
        super().__init__("username_cooldown", 409)
        self.available_at = available_at


class ProfileEditor(Protocol):
    async def own_profile(self, actor: UUID) -> OwnProfile: ...

    async def public_profile(self, account_id: UUID) -> PublicProfile: ...

    async def edit_profile(
        self,
        actor: UUID,
        expected_version: int,
        *,
        display_name: str | None,
        username: str | None,
        bio: str | None,
        set_bio: bool,
    ) -> OwnProfile: ...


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
        self,
        code: str,
        login: str,
        password: str,
        username: str,
        display_name: str,
        invite_id: UUID | None = None,
    ) -> Profile: ...

    async def bootstrap_admin(
        self, login: str, password: str, username: str, display_name: str
    ) -> Profile: ...


class ProfileReader(Protocol):
    async def find_profile(self, username: str) -> Profile: ...

    async def me(self, actor_id: UUID) -> Profile: ...


class ProfileService(ProfileReader, Protocol):
    async def issue_invite(
        self, actor_id: UUID, max_uses: int = 1, ttl_days: int = 7, request_id: UUID | None = None
    ) -> IssuedInvite: ...

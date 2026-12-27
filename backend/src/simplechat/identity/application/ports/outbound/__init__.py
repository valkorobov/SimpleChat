from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol
from uuid import UUID

from simplechat.identity.application.ports.inbound import Profile, PublicProfile, PublishedProfile
from simplechat.identity.domain import Invitation


@dataclass(frozen=True, slots=True)
class Credentials:
    profile: Profile
    password_hash: str | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class StoredProfile(PublicProfile):
    profile_version: int
    username_changed_at: datetime | None


class Passwords(Protocol):
    async def hash(self, password: str) -> str: ...

    async def verify(self, password: str, password_hash: str | None) -> bool: ...


class InvitationSecrets(Protocol):
    def generate(self) -> str: ...

    def digest(self, code: str) -> bytes: ...


class AccountStore(Protocol):
    async def lock_empty_registry(self) -> bool: ...

    async def lock_first_admin(self) -> UUID | None: ...

    async def lock_admin(self, account_id: UUID) -> bool: ...

    async def lock_usernames(self, first: str, second: str | None = None) -> None: ...

    async def profile(self, account_id: UUID, *, lock: bool = False) -> StoredProfile | None: ...

    async def save_profile(self, profile: StoredProfile) -> StoredProfile: ...

    async def add_account(
        self,
        profile: Profile,
        login: str,
        password_hash: str,
        created_at: datetime,
        *,
        is_admin: bool,
    ) -> None: ...

    async def credentials(self, login: str) -> Credentials | None: ...

    async def profiles(self, account_ids: set[UUID]) -> dict[UUID, Profile]: ...

    async def find_profile(self, username: str) -> Profile | None: ...

    async def published(self, key: UUID | str) -> PublishedProfile | None: ...

    async def published_profiles(self, ids: set[UUID]) -> list[PublishedProfile]: ...

    async def export_profiles(self, after: UUID | None, limit: int) -> list[PublishedProfile]: ...

    async def add_invite(self, invite: Invitation, digest: bytes) -> None: ...

    async def lock_invite(self, digest: bytes) -> Invitation | None: ...

    async def redeem(self, invite_id: UUID, account_id: UUID, redeemed_at: datetime) -> None: ...

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from uuid import UUID

from simplechat.identity.application.ports.inbound import (
    IssuedInvite,
    OwnProfile,
    Profile,
    ProfileConflict,
    PublicProfile,
    PublishedProfile,
    UsernameCooldown,
)
from simplechat.identity.application.ports.outbound import (
    AccountStore,
    Credentials,
    InvitationSecrets,
    Passwords,
    StoredProfile,
)
from simplechat.identity.application.ports.outbound.security import SecurityRecorder
from simplechat.identity.domain import (
    InvalidField,
    Invitation,
    normalize_display_name,
    normalize_login,
    normalize_username,
    validate_invite_limits,
    validate_password,
)
from simplechat.identity.domain.profile import ProfilePolicy, available_at, normalize_bio
from simplechat.identity.domain.sessions import DeviceInfo
from simplechat.shared.errors import AppError
from simplechat.shared.ports import Clock, Ids, UnitOfWork


@dataclass(slots=True)
class AccountService:
    uow: UnitOfWork
    store: AccountStore
    passwords: Passwords
    secrets: InvitationSecrets
    clock: Clock
    ids: Ids
    security: SecurityRecorder | None = None
    policy: ProfilePolicy = ProfilePolicy()

    def _new_account(
        self, login: str, password: str, username: str, display_name: str
    ) -> tuple[str, Profile]:
        try:
            login = normalize_login(login)
            validate_password(password)
            username = normalize_username(username)
            display_name = normalize_display_name(display_name)
        except InvalidField as exc:
            raise AppError(str(exc), 422) from None
        return login, Profile(self.ids.new(), username, display_name)

    async def bootstrap_admin(
        self, login: str, password: str, username: str, display_name: str
    ) -> Profile:
        login, profile = self._new_account(login, password, username, display_name)
        password_hash = await self.passwords.hash(password)
        async with self.uow.transaction():
            if not await self.store.lock_empty_registry():
                raise AppError("already_initialized", 409)
            await self.store.lock_usernames(profile.username)
            await self.store.add_account(
                profile, login, password_hash, self.clock.now(), is_admin=True
            )
        return profile

    async def issue_invite(
        self, actor_id: UUID, max_uses: int = 1, ttl_days: int = 7
    ) -> IssuedInvite:
        try:
            validate_invite_limits(max_uses, ttl_days)
        except InvalidField as exc:
            raise AppError(str(exc), 422) from None
        async with self.uow.transaction():
            if not await self.store.lock_admin(actor_id):
                raise AppError("forbidden", 403)
            return await self._save_invite(actor_id, max_uses, ttl_days)

    async def demo_invites(self, random_password: str) -> tuple[IssuedInvite, IssuedInvite]:
        """Operator-only local fixture. No HTTP entry point, no password retrieval."""
        login, profile = self._new_account(
            "local_operator", random_password, "demo_admin", "Администратор демо"
        )
        password_hash = await self.passwords.hash(random_password)
        async with self.uow.transaction():
            issuer = await self.store.lock_first_admin()
            if issuer is None:
                if await self.store.lock_empty_registry():
                    await self.store.lock_usernames(profile.username)
                    await self.store.add_account(
                        profile, login, password_hash, self.clock.now(), is_admin=True
                    )
                    issuer = profile.account_id
                else:
                    # A concurrent bootstrap may have created the first administrator.
                    issuer = await self.store.lock_first_admin()
                    if issuer is None:
                        raise AppError("admin_required", 409)
            return await self._save_invite(issuer), await self._save_invite(issuer)

    async def _save_invite(
        self, actor_id: UUID, max_uses: int = 1, ttl_days: int = 7
    ) -> IssuedInvite:
        now = self.clock.now()
        code = self.secrets.generate()
        invite = Invitation(
            invite_id=self.ids.new(),
            issuer_id=actor_id,
            created_at=now,
            expires_at=now + timedelta(days=ttl_days),
            max_uses=max_uses,
        )
        await self.store.add_invite(invite, self.secrets.digest(code))
        return IssuedInvite(invite.invite_id, code, max_uses, invite.expires_at)

    async def register(
        self, code: str, login: str, password: str, username: str, display_name: str
    ) -> Profile:
        login, profile = self._new_account(login, password, username, display_name)
        if not code or len(code) > 128:
            raise AppError("invalid_invite", 400)
        digest = self.secrets.digest(code)
        # Keep expensive password hashing outside the critical section.
        password_hash = await self.passwords.hash(password)
        async with self.uow.transaction():
            invite = await self.store.lock_invite(digest)
            if invite is None:
                raise AppError("invalid_invite", 400)
            await self.store.lock_usernames(profile.username)
            now = self.clock.now()
            if not invite.can_redeem(now):
                raise AppError("invalid_invite", 400)
            await self.store.add_account(profile, login, password_hash, now, is_admin=False)
            await self.store.redeem(invite.invite_id, profile.account_id, now)
        return profile

    async def verify_password(
        self, login: str, password: str, *, device: DeviceInfo | None = None
    ) -> Credentials:
        try:
            login = normalize_login(login)
            validate_password(password)
        except InvalidField as exc:
            raise AppError(str(exc), 422) from None
        async with self.uow.transaction(snapshot=True):
            credentials = await self.store.credentials(login)
        password_hash = credentials.password_hash if credentials else None
        valid = await self.passwords.verify(password, password_hash)
        if not valid or credentials is None:
            # Commit the attempt before returning the same public error for all failures.
            if credentials is not None and device is not None and self.security is not None:
                async with self.uow.transaction():
                    await self.security.record(
                        credentials.profile.account_id,
                        "login_failed",
                        self.clock.now(),
                        None,
                        device,
                    )
            raise AppError("invalid_credentials", 401)
        return credentials

    async def profiles(self, account_ids: set[UUID]) -> dict[UUID, Profile]:
        return await self.store.profiles(account_ids)

    async def published(self, key: UUID | str) -> PublishedProfile:
        async with self.uow.transaction(snapshot=True):
            result = await self.store.published(key)
        if result is None:
            raise AppError("profile_not_found", 404)
        return result

    async def published_profiles(self, ids: set[UUID]) -> list[PublishedProfile]:
        async with self.uow.transaction(snapshot=True):
            return await self.store.published_profiles(ids)

    async def export_profiles(self, after: UUID | None, limit: int) -> list[PublishedProfile]:
        async with self.uow.transaction(snapshot=True):
            return await self.store.export_profiles(after, limit)

    async def find_profile(self, username: str) -> Profile:
        try:
            username = normalize_username(username)
        except InvalidField as exc:
            raise AppError(str(exc), 422) from None
        async with self.uow.transaction(snapshot=True):
            result = await self.store.find_profile(username)
        if result is None:
            raise AppError("profile_not_found", 404)
        return result

    async def me(self, actor_id: UUID) -> Profile:
        async with self.uow.transaction(snapshot=True):
            result = (await self.profiles({actor_id})).get(actor_id)
        if result is None:
            raise AppError("profile_not_found", 404)
        return result

    def _owner(self, profile: StoredProfile, now: datetime) -> OwnProfile:
        edit = self.policy.permits(profile.account_id)
        return OwnProfile(
            profile.account_id,
            profile.username,
            profile.display_name,
            profile.bio,
            profile.profile_version,
            edit,
            edit and self.policy.rename,
            available_at(profile.username_changed_at, now),
        )

    async def _read(self, account_id: UUID, *, lock: bool = False) -> StoredProfile:
        row = await self.store.profile(account_id, lock=lock)
        if row is None:
            raise AppError("profile_not_found", 404)
        return row

    async def own_profile(self, actor: UUID) -> OwnProfile:
        async with self.uow.transaction(snapshot=True):
            return self._owner(await self._read(actor), self.clock.now())

    async def public_profile(self, account_id: UUID) -> PublicProfile:
        async with self.uow.transaction(snapshot=True):
            row = await self._read(account_id)
        return PublicProfile(row.account_id, row.username, row.display_name, row.bio)

    async def edit_profile(
        self,
        actor: UUID,
        expected_version: int,
        *,
        display_name: str | None,
        username: str | None,
        bio: str | None,
        set_bio: bool,
    ) -> OwnProfile:
        if not self.policy.permits(actor) or (username is not None and not self.policy.rename):
            raise AppError("forbidden", 403)
        if (username is not None) == (display_name is not None or set_bio):
            raise AppError("invalid_request", 422)
        async with self.uow.transaction():
            row = await self._read(actor, lock=True)
            if expected_version != row.profile_version:
                raise ProfileConflict(self._owner(row, self.clock.now()))
            try:
                name = normalize_username(username) if username is not None else row.username
                display = (
                    normalize_display_name(display_name)
                    if display_name is not None
                    else row.display_name
                )
                about = normalize_bio(bio) if set_bio else row.bio
            except InvalidField as exc:
                raise AppError(str(exc), 422) from None
            if name != row.username:
                await self.store.lock_usernames(row.username, name)
            now = self.clock.now()
            next_profile = replace(row, display_name=display, bio=about)
            if name != row.username:
                next_change = available_at(row.username_changed_at, now)
                if next_change:
                    raise UsernameCooldown(next_change)
                next_profile = replace(row, username=name, username_changed_at=now)
            if next_profile == row:
                return self._owner(row, now)
            updated = await self.store.save_profile(next_profile)
        return self._owner(updated, now)

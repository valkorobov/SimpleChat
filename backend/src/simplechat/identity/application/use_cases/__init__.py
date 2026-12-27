from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from simplechat.identity.application.ports.inbound import IssuedInvite, Profile, PublishedProfile
from simplechat.identity.application.ports.outbound import (
    AccountStore,
    Credentials,
    InvitationSecrets,
    Passwords,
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
            now = self.clock.now()
            if invite is None or not invite.can_redeem(now):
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

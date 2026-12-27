"""Invitation management. All state, audit and personal refresh hints commit together."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from simplechat.identity.application.ports.inbound import IssuedInvite
from simplechat.identity.application.ports.inbound.invites import (
    InviteAccess,
    InviteAuditEntry,
    InviteGrant,
    InviteInfo,
    InvitePage,
    InviteRedemption,
    InviteStatus,
)
from simplechat.identity.application.ports.outbound import AccountStore, InvitationSecrets
from simplechat.identity.application.ports.outbound.invites import InviteChanges
from simplechat.identity.domain import (
    MAX_INVITE_USES,
    InvalidField,
    Invitation,
    normalize_username,
    validate_invite_limits,
)
from simplechat.identity.domain.invites import Grant, IssuancePolicy
from simplechat.shared.errors import AppError
from simplechat.shared.ports import Clock, Ids, UnitOfWork


@dataclass(slots=True)
class InviteService:
    uow: UnitOfWork
    store: AccountStore
    secrets: InvitationSecrets
    clock: Clock
    ids: Ids
    changes: InviteChanges | None

    async def changed(self, issuer: UUID | None = None) -> None:
        if self.changes is not None:
            recipients = await self.store.invite_recipients(delegates=issuer is None)
            if issuer is not None:
                recipients.add(issuer)
            await self.changes.users_changed(recipients)

    async def _admin(self, actor: UUID) -> None:
        if not await self.store.admin(actor):
            raise AppError("forbidden", 403)

    async def _authority(self, actor: UUID, *, lock: bool = False) -> Grant | None:
        if await self.store.admin(actor, lock=lock):
            return None
        grant = await self.store.invite_grant(actor, lock=lock)
        if grant is None or not grant.enabled:
            raise AppError("forbidden", 403)
        return grant

    async def _access(self, uid: UUID, policy: IssuancePolicy, grant: Grant | None) -> InviteAccess:
        active = await self.store.reservation(uid if grant is not None else None, self.clock.now())
        if grant is None:
            return InviteAccess(
                "admin", policy.enabled, policy.version, None, 0, 0, None, active.next_expiry
            )
        return InviteAccess(
            "delegate",
            policy.enabled,
            policy.version,
            grant.quota,
            grant.used,
            active.places,
            grant.available(active.places),
            active.next_expiry,
        )

    async def access(self, uid: UUID) -> InviteAccess:
        async with self.uow.transaction(snapshot=True):
            grant = None
            if not await self.store.admin(uid):
                grant = await self.store.invite_grant(uid)
                if grant is None or not grant.enabled:
                    return InviteAccess("none", False, 0, None, 0, 0, None, None)
            return await self._access(uid, await self.store.invite_policy(), grant)

    async def issue(
        self, actor: UUID, max_uses: int, ttl_days: int, request_id: UUID | None
    ) -> IssuedInvite:
        try:
            validate_invite_limits(max_uses, ttl_days)
        except InvalidField as exc:
            raise AppError(str(exc), 422) from None
        async with self.uow.transaction():
            # Only issuance takes a shared policy lock. Existing codes survive a pause.
            policy = await self.store.invite_policy("read")
            grant = await self._authority(actor, lock=True)
            if request_id is not None and await self.store.issued(actor, request_id):
                raise AppError("invite_request_repeated", 409)
            if not policy.enabled:
                raise AppError("invite_issuance_paused", 409)
            now = self.clock.now()
            if grant is not None:
                reserved = await self.store.reservation(actor, now)
                if grant.available(reserved.places) < max_uses:
                    raise AppError("invite_quota_exceeded", 409)
            invite = await self.create_locked(actor, now, max_uses, ttl_days, request_id)
            await self.changed(actor)
            return invite

    async def create_locked(
        self,
        issuer: UUID,
        now: datetime,
        max_uses: int = 1,
        ttl_days: int = 7,
        request_id: UUID | None = None,
    ) -> IssuedInvite:
        code = self.secrets.generate()
        invite = Invitation(
            self.ids.new(),
            issuer,
            now,
            now + timedelta(days=ttl_days),
            max_uses,
            request_id=request_id,
        )
        await self.store.add_invite(invite, self.secrets.digest(code))
        await self.store.audit_invite(
            now,
            issuer,
            issuer,
            invite.invite_id,
            "issued",
            {"max_uses": max_uses, "ttl_days": ttl_days},
        )
        return IssuedInvite(invite.invite_id, code, max_uses, invite.expires_at)

    async def history(
        self,
        actor: UUID,
        status: InviteStatus | None,
        issuer_id: UUID | None,
        request_id: UUID | None,
        cursor: str | None,
        limit: int,
    ) -> InvitePage[InviteInfo]:
        async with self.uow.transaction(snapshot=True):
            grant = await self._authority(actor)
            # Request IDs are unique only for the authenticated issuer.
            if grant is not None or request_id is not None:
                if issuer_id is not None and issuer_id != actor:
                    raise AppError("invite_not_found", 404)
                issuer_id = actor
            return await self.store.invite_list(
                self.clock.now(), status, issuer_id, request_id, cursor, limit
            )

    async def _revoke(
        self,
        actor: UUID,
        issuer: UUID,
        now: datetime,
        invite_id: UUID | None = None,
    ) -> int:
        closed = await self.store.revoke_invites(issuer, now, invite_id)
        for key in closed:
            await self.store.audit_invite(
                now,
                actor,
                issuer,
                key,
                "revoked",
                {"reason": "manual" if invite_id is not None else "grant_revoked"},
            )
        return len(closed)

    async def revoke(self, actor: UUID, invite_id: UUID) -> InviteInfo:
        async with self.uow.transaction():
            grant = await self._authority(actor)
            invite = await self.store.invitation(invite_id)
            if invite is None or (grant is not None and invite.issuer_id != actor):
                raise AppError("invite_not_found", 404)
            issuer = invite.issuer_id
            if not await self.store.admin(issuer, lock=True):
                authority = await self.store.invite_grant(issuer, lock=True)
                if grant is not None and (authority is None or not authority.enabled):
                    raise AppError("forbidden", 403)
            invite = await self.store.invitation(invite_id, lock=True)
            if invite is None or invite.issuer_id != issuer:
                raise AppError("invite_not_found", 404)
            now = self.clock.now()
            revoked_at = invite.revoked_at
            if invite.can_redeem(now):
                await self._revoke(actor, issuer, now, invite_id)
                revoked_at = now
                await self.changed(issuer)
            profile = (await self.store.profiles({issuer}))[issuer]
            status: InviteStatus = (
                "revoked"
                if revoked_at
                else ("exhausted" if invite.uses == invite.max_uses else "expired")
            )
            return InviteInfo(
                invite_id,
                issuer,
                profile.username,
                invite.max_uses,
                invite.uses,
                invite.created_at,
                invite.expires_at,
                revoked_at,
                status,
            )

    async def set_grant(
        self,
        actor: UUID,
        uid: UUID,
        enabled: bool,
        quota: int,
        expected_version: int,
        username: str | None,
    ) -> InviteGrant:
        async with self.uow.transaction():
            await self._admin(actor)
            if not 0 <= quota <= MAX_INVITE_USES:
                raise AppError("invalid_request", 422)
            # The account is also locked before renaming a profile. Its UUID and
            # current username must still refer to the profile selected by the admin.
            is_admin = await self.store.admin(uid, lock=True)
            if is_admin is None:
                raise AppError("profile_not_found", 404)
            if is_admin:
                raise AppError("invalid_request", 422)
            current = await self.store.invite_grant(uid, lock=True)
            if expected_version != (current.version if current else 0):
                raise AppError("invite_conflict", 409)
            if not enabled and not current:
                raise AppError("invite_grant_not_found", 404)
            profile = (await self.store.profiles({uid}))[uid]
            if enabled:
                try:
                    expected_name = normalize_username(username or "")
                except InvalidField:
                    raise AppError("invalid_username", 422) from None
                if profile.username != expected_name:
                    raise AppError("invite_target_changed", 409)
            now = self.clock.now()
            used = current.used if current else 0
            active = await self.store.reservation(uid, now)
            if quota < used + active.places:
                raise AppError("invite_quota_too_low", 409)
            grant = Grant(uid, enabled, quota, used, expected_version)
            if grant != current:
                count = await self._revoke(actor, uid, now) if not enabled else 0
                grant = Grant(uid, enabled, quota, used, expected_version + 1)
                await self.store.save_grant(grant, now)
                await self.store.audit_invite(
                    now,
                    actor,
                    uid,
                    None,
                    "grant_changed",
                    {
                        "enabled": enabled,
                        "quota": quota,
                        "previous_quota": current.quota if current else None,
                        "previous_enabled": current.enabled if current else False,
                        "revoked_count": count,
                    },
                )
                await self.changed(uid)
            return InviteGrant(
                uid,
                profile.username,
                enabled,
                quota,
                used,
                active.places if enabled else 0,
                grant.available(active.places),
                grant.version,
                active.count if enabled else 0,
            )

    async def set_policy(self, actor: UUID, enabled: bool, expected_version: int) -> InviteAccess:
        async with self.uow.transaction():
            await self._admin(actor)
            current = await self.store.invite_policy("write")
            if expected_version != current.version:
                raise AppError("invite_conflict", 409)
            if enabled != current.enabled:
                current = IssuancePolicy(enabled, current.version + 1)
                await self.store.save_policy(current)
                await self.store.audit_invite(
                    self.clock.now(),
                    actor,
                    None,
                    None,
                    "policy_changed",
                    {"issuance_enabled": enabled},
                )
                await self.changed()
            return await self._access(actor, current, None)

    async def grants(
        self, actor: UUID, uid: UUID | None, cursor: str | None, limit: int
    ) -> InvitePage[InviteGrant]:
        async with self.uow.transaction(snapshot=True):
            await self._admin(actor)
            return await self.store.grants(self.clock.now(), uid, cursor, limit)

    async def redemptions(
        self, actor: UUID, invite_id: UUID, cursor: str | None, limit: int
    ) -> InvitePage[InviteRedemption]:
        async with self.uow.transaction(snapshot=True):
            await self._admin(actor)
            if await self.store.invitation(invite_id) is None:
                raise AppError("invite_not_found", 404)
            return await self.store.redemptions(invite_id, cursor, limit)

    async def audit(
        self,
        actor: UUID,
        actor_id: UUID | None,
        target_id: UUID | None,
        action: str | None,
        cursor: str | None,
        limit: int,
    ) -> InvitePage[InviteAuditEntry]:
        async with self.uow.transaction(snapshot=True):
            await self._admin(actor)
            return await self.store.invite_audit(actor_id, target_id, action, cursor, limit)

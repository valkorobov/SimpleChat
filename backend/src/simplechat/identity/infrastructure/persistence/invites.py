"""Invitation persistence. The issuer account serializes changes, even before a grant exists."""

from datetime import UTC, datetime, timedelta
from typing import Literal, cast
from uuid import UUID, uuid4

from sqlalchemy import and_, case, func, select, true, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql import ColumnElement

from simplechat.identity.application.ports.inbound.invites import (
    InviteAuditEntry,
    InviteGrant,
    InviteInfo,
    InvitePage,
    InviteRedemption,
    InviteStatus,
)
from simplechat.identity.domain import Invitation
from simplechat.identity.domain.invites import Grant, IssuancePolicy, Reservation
from simplechat.shared.errors import AppError

from .models import (
    AccountRow,
    InviteAuditRow,
    InviteGrantRow,
    InvitePolicyRow,
    InviteRedemptionRow,
    InviteRow,
    ProfileRow,
)


def _before(cursor: str) -> tuple[datetime, UUID]:
    # The cursor is only a position. Every query reapplies the current caller's scope.
    try:
        stamp, key = cursor.split("_", 1)
        at = datetime.fromisoformat(stamp)
        if at.utcoffset() != timedelta(0):
            raise ValueError
        return at, UUID(key)
    except ValueError:
        raise AppError("invalid_cursor", 422) from None


def _page[T](rows: list[tuple[datetime, UUID, T]], limit: int) -> InvitePage[T]:
    cursor = None
    if len(rows) > limit:
        at, key, _ = rows[limit - 1]
        cursor = f"{at.astimezone(UTC).isoformat()}_{key.hex}"
    return InvitePage([item for _, _, item in rows[:limit]], cursor)


def _active(now: datetime) -> ColumnElement[bool]:
    return and_(
        InviteRow.revoked_at.is_(None),
        InviteRow.uses < InviteRow.max_uses,
        InviteRow.expires_at > now,
    )


def _invitation(row: InviteRow) -> Invitation:
    return Invitation(
        row.id,
        row.issuer_id,
        row.created_at,
        row.expires_at,
        row.max_uses,
        row.uses,
        row.revoked_at,
        row.request_id,
    )


class SqlInvitations:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def admin(self, account_id: UUID, *, lock: bool = False) -> bool | None:
        query = select(AccountRow.is_admin).where(AccountRow.id == account_id)
        if lock:
            query = query.with_for_update()
        return (await self.session.execute(query)).scalar_one_or_none()

    async def invite_policy(self, lock: Literal["read", "write"] | None = None) -> IssuancePolicy:
        stmt = select(InvitePolicyRow.issuance_enabled, InvitePolicyRow.version)
        if lock:
            stmt = stmt.with_for_update(read=lock == "read")
        enabled, version = (await self.session.execute(stmt)).one()
        return IssuancePolicy(enabled, version)

    async def save_policy(self, policy: IssuancePolicy) -> None:
        await self.session.execute(
            update(InvitePolicyRow)
            .where(InvitePolicyRow.id == 1)
            .values(issuance_enabled=policy.enabled, version=policy.version)
        )

    async def invite_grant(self, uid: UUID, *, lock: bool = False) -> Grant | None:
        query = select(InviteGrantRow).where(InviteGrantRow.account_id == uid)
        if lock:
            query = query.with_for_update()
        row = await self.session.scalar(query.execution_options(populate_existing=True))
        if row is None:
            return None
        return Grant(uid, row.enabled, row.quota, row.used, row.version)

    async def save_grant(self, grant: Grant, now: datetime) -> None:
        values = dict(
            enabled=grant.enabled, quota=grant.quota, version=grant.version, updated_at=now
        )
        await self.session.execute(
            insert(InviteGrantRow)
            .values(account_id=grant.account_id, **values)
            .on_conflict_do_update(index_elements=[InviteGrantRow.account_id], set_=values)
        )

    async def reservation(self, issuer_id: UUID | None, now: datetime) -> Reservation:
        q = select(
            func.coalesce(func.sum(InviteRow.max_uses - InviteRow.uses), 0),
            func.count(),
            func.min(InviteRow.expires_at),
        ).where(_active(now))
        if issuer_id is not None:
            q = q.where(InviteRow.issuer_id == issuer_id)
        places, count, next_expiry = (await self.session.execute(q)).one()
        return Reservation(places, count, next_expiry)

    async def issued(self, uid: UUID, request_id: UUID) -> bool:
        q = select(InviteRow.id).where(
            InviteRow.issuer_id == uid, InviteRow.request_id == request_id
        )
        return await self.session.scalar(q) is not None

    async def add_invite(self, invite: Invitation, digest: bytes) -> None:
        # The audit record references this invitation in the same transaction.
        await self.session.execute(
            insert(InviteRow).values(
                id=invite.invite_id,
                issuer_id=invite.issuer_id,
                code_hash=digest,
                max_uses=invite.max_uses,
                uses=invite.uses,
                created_at=invite.created_at,
                expires_at=invite.expires_at,
                request_id=invite.request_id,
            )
        )

    async def invitation(self, invite_id: UUID, *, lock: bool = False) -> Invitation | None:
        q = select(InviteRow).where(InviteRow.id == invite_id)
        if lock:
            q = q.with_for_update()
        row = await self.session.scalar(q.execution_options(populate_existing=True))
        return _invitation(row) if row is not None else None

    async def lock_invite(self, digest: bytes) -> Invitation | None:
        issuer = await self.session.scalar(
            select(InviteRow.issuer_id).where(InviteRow.code_hash == digest)
        )
        if issuer is None:
            return None
        if not await self.admin(issuer, lock=True):
            grant = await self.invite_grant(issuer, lock=True)
            if grant is None or not grant.enabled or grant.used >= grant.quota:
                return None
        query = (
            select(InviteRow)
            .where(InviteRow.code_hash == digest, InviteRow.issuer_id == issuer)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        row = await self.session.scalar(query)
        return _invitation(row) if row is not None else None

    async def redeem(self, invite_id: UUID, account_id: UUID, redeemed_at: datetime) -> None:
        issuer = (
            await self.session.execute(
                update(InviteRow)
                .where(InviteRow.id == invite_id)
                .values(uses=InviteRow.uses + 1)
                .returning(InviteRow.issuer_id)
            )
        ).scalar_one()
        # Administrator accounts have no grant. A delegate's row is already locked.
        await self.session.execute(
            update(InviteGrantRow)
            .where(InviteGrantRow.account_id == issuer)
            .values(used=InviteGrantRow.used + 1)
        )
        self.session.add(
            InviteRedemptionRow(invite_id=invite_id, account_id=account_id, redeemed_at=redeemed_at)
        )

    async def revoke_invites(
        self, issuer_id: UUID, now: datetime, invite_id: UUID | None = None
    ) -> list[UUID]:
        targets = select(InviteRow.id).where(InviteRow.issuer_id == issuer_id, _active(now))
        if invite_id is not None:
            targets = targets.where(InviteRow.id == invite_id)
        targets = targets.order_by(InviteRow.id).with_for_update()
        stmt = (
            update(InviteRow)
            .where(InviteRow.id.in_(targets))
            .values(revoked_at=now)
            .returning(InviteRow.id)
            .execution_options(synchronize_session=False)
        )
        return list(await self.session.scalars(stmt))

    async def invite_list(
        self,
        now: datetime,
        status: InviteStatus | None,
        issuer_id: UUID | None,
        request_id: UUID | None,
        cursor: str | None,
        limit: int,
    ) -> InvitePage[InviteInfo]:
        i = InviteRow
        state = case(
            (i.revoked_at.is_not(None), "revoked"),
            (i.uses >= i.max_uses, "exhausted"),
            (i.expires_at <= now, "expired"),
            else_="active",
        )
        # Select only public fields. The code hash never leaves verification queries.
        q = select(
            i.id,
            i.issuer_id,
            ProfileRow.username,
            i.max_uses,
            i.uses,
            i.created_at,
            i.expires_at,
            i.revoked_at,
            state,
        ).join(ProfileRow, ProfileRow.account_id == i.issuer_id)
        if issuer_id is not None:
            q = q.where(i.issuer_id == issuer_id)
        if request_id is not None:
            q = q.where(i.request_id == request_id)
        if status:
            q = q.where(state == status)
        if cursor is not None:
            q = q.where(tuple_(i.created_at, i.id) < _before(cursor))
        result = await self.session.execute(
            q.order_by(i.created_at.desc(), i.id.desc()).limit(limit + 1)
        )
        return _page(
            [
                (
                    at,
                    k,
                    InviteInfo(
                        k, issuer, name, maximum, used, at, end, revoked, cast(InviteStatus, kind)
                    ),
                )
                for k, issuer, name, maximum, used, at, end, revoked, kind in result
            ],
            limit,
        )

    async def redemptions(
        self, invite_id: UUID, cursor: str | None, limit: int
    ) -> InvitePage[InviteRedemption]:
        r = InviteRedemptionRow
        q = (
            select(r.account_id, ProfileRow.username, r.redeemed_at)
            .join(ProfileRow, ProfileRow.account_id == r.account_id)
            .where(r.invite_id == invite_id)
        )
        if cursor is not None:
            q = q.where(tuple_(r.redeemed_at, r.account_id) < _before(cursor))
        result = await self.session.execute(
            q.order_by(r.redeemed_at.desc(), r.account_id.desc()).limit(limit + 1)
        )
        return _page([(at, k, InviteRedemption(k, name, at)) for k, name, at in result], limit)

    async def grants(
        self, now: datetime, uid: UUID | None, cursor: str | None, limit: int
    ) -> InvitePage[InviteGrant]:
        g = InviteGrantRow
        # The lateral aggregate uses the partial index only for issuers in this page.
        active = (
            select(
                func.coalesce(func.sum(InviteRow.max_uses - InviteRow.uses), 0).label("places"),
                func.count().label("n"),
            )
            .where(InviteRow.issuer_id == g.account_id, _active(now))
            .lateral()
        )
        q = (
            select(g, ProfileRow.username, active.c.places, active.c.n)
            .join(ProfileRow, ProfileRow.account_id == g.account_id)
            .join(active, true())
        )
        if uid is not None:
            q = q.where(g.account_id == uid)
        if cursor is not None:
            q = q.where(tuple_(g.updated_at, g.account_id) < _before(cursor))
        result = await self.session.execute(
            q.order_by(g.updated_at.desc(), g.account_id.desc()).limit(limit + 1)
        )
        return _page(
            [
                (
                    row.updated_at,
                    row.account_id,
                    InviteGrant(
                        row.account_id,
                        name,
                        row.enabled,
                        row.quota,
                        row.used,
                        places,
                        row.quota - row.used - places if row.enabled else 0,
                        row.version,
                        count,
                    ),
                )
                for row, name, places, count in result
            ],
            limit,
        )

    async def invite_audit(
        self,
        actor_id: UUID | None,
        target_id: UUID | None,
        action: str | None,
        cursor: str | None,
        limit: int,
    ) -> InvitePage[InviteAuditEntry]:
        a = InviteAuditRow
        actor, target = aliased(ProfileRow), aliased(ProfileRow)
        q = (
            select(a, actor.username, target.username)
            .outerjoin(actor, actor.account_id == a.actor_id)
            .outerjoin(target, target.account_id == a.target_id)
        )
        if actor_id is not None:
            q = q.where(a.actor_id == actor_id)
        if target_id is not None:
            q = q.where(a.target_id == target_id)
        if action is not None:
            q = q.where(a.action == action)
        if cursor is not None:
            q = q.where(tuple_(a.created_at, a.id) < _before(cursor))
        result = await self.session.execute(
            q.order_by(a.created_at.desc(), a.id.desc()).limit(limit + 1)
        )
        return _page(
            [
                (
                    row.created_at,
                    row.id,
                    InviteAuditEntry(
                        row.created_at,
                        row.actor_id,
                        row.target_id,
                        name,
                        subject,
                        row.invite_id,
                        row.action,
                        row.details,
                    ),
                )
                for row, name, subject in result
            ],
            limit,
        )

    async def audit_invite(
        self,
        now: datetime,
        actor_id: UUID,
        target_id: UUID | None,
        invite_id: UUID | None,
        action: str,
        details: dict[str, object],
    ) -> None:
        self.session.add(
            InviteAuditRow(
                id=uuid4(),
                created_at=now,
                actor_id=actor_id,
                target_id=target_id,
                invite_id=invite_id,
                action=action,
                details=details,
            )
        )

    async def invite_recipients(self, *, delegates: bool = False) -> set[UUID]:
        query = select(AccountRow.id).where(AccountRow.is_admin)
        if delegates:
            grant_ids = select(InviteGrantRow.account_id).where(InviteGrantRow.enabled)
            return set(await self.session.scalars(query.union_all(grant_ids)))
        return set(await self.session.scalars(query))

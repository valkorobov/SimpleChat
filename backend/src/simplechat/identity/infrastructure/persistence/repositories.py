from datetime import datetime
from uuid import UUID

from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from simplechat.identity.application.ports.inbound import Profile, PublishedProfile
from simplechat.identity.application.ports.outbound import Credentials
from simplechat.identity.domain import Invitation
from simplechat.shared.errors import AppError

from .models import AccountRow, InviteRedemptionRow, InviteRow, ProfileRow


def _profile(row: ProfileRow) -> Profile:
    return Profile(row.account_id, row.username, row.display_name)


def _published(row: ProfileRow) -> PublishedProfile:
    return PublishedProfile(row.account_id, row.username, row.display_name, row.profile_version)


class SqlAccountStore:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def lock_empty_registry(self) -> bool:
        # Only the bootstrap command needs to serialize creation in an empty table.
        await self.session.execute(text("LOCK TABLE accounts IN SHARE ROW EXCLUSIVE MODE"))
        return await self.session.scalar(select(AccountRow.id).limit(1)) is None

    async def lock_first_admin(self) -> UUID | None:
        query = (
            select(AccountRow.id)
            .where(AccountRow.is_admin.is_(True))
            .order_by(AccountRow.created_at, AccountRow.id)
            .limit(1)
            .with_for_update()
        )
        return (await self.session.execute(query)).scalar_one_or_none()

    async def lock_admin(self, account_id: UUID) -> bool:
        query = select(AccountRow.is_admin).where(AccountRow.id == account_id).with_for_update()
        return await self.session.scalar(query) is True

    async def add_account(
        self,
        profile: Profile,
        login: str,
        password_hash: str,
        created_at: datetime,
        *,
        is_admin: bool,
    ) -> None:
        account = (
            insert(AccountRow)
            .values(
                id=profile.account_id,
                login=login,
                password_hash=password_hash,
                is_admin=is_admin,
                created_at=created_at,
            )
            .on_conflict_do_nothing(index_elements=[AccountRow.login])
            .returning(AccountRow.id)
        )
        if await self.session.scalar(account) is None:
            raise AppError("login_taken", 409)
        public = (
            insert(ProfileRow)
            .values(
                account_id=profile.account_id,
                username=profile.username,
                display_name=profile.display_name,
            )
            .on_conflict_do_nothing(index_elements=[ProfileRow.username])
            .returning(ProfileRow.account_id)
        )
        if await self.session.scalar(public) is None:
            raise AppError("username_taken", 409)

    async def credentials(self, login: str) -> Credentials | None:
        query = (
            select(ProfileRow, AccountRow.password_hash)
            .join(AccountRow, ProfileRow.account_id == AccountRow.id)
            .where(AccountRow.login == login)
        )
        result = (await self.session.execute(query)).one_or_none()
        if result is None:
            return None
        return Credentials(_profile(result[0]), result[1])

    async def profiles(self, account_ids: set[UUID]) -> dict[UUID, Profile]:
        if not account_ids:
            return {}
        query = select(ProfileRow).where(ProfileRow.account_id.in_(account_ids))
        rows = await self.session.scalars(query)
        return {row.account_id: _profile(row) for row in rows}

    async def find_profile(self, username: str) -> Profile | None:
        row = await self.session.scalar(select(ProfileRow).where(ProfileRow.username == username))
        return _profile(row) if row is not None else None

    async def published(self, key: UUID | str) -> PublishedProfile | None:
        column = ProfileRow.account_id if isinstance(key, UUID) else ProfileRow.username
        row = await self.session.scalar(select(ProfileRow).where(column == key))
        return _published(row) if row is not None else None

    async def export_profiles(self, after: UUID | None, limit: int) -> list[PublishedProfile]:
        query = select(ProfileRow).order_by(ProfileRow.account_id).limit(limit)
        if after is not None:
            query = query.where(ProfileRow.account_id > after)
        return [_published(row) for row in await self.session.scalars(query)]

    async def add_invite(self, invite: Invitation, digest: bytes) -> None:
        self.session.add(
            InviteRow(
                id=invite.invite_id,
                issuer_id=invite.issuer_id,
                code_hash=digest,
                max_uses=invite.max_uses,
                uses=invite.uses,
                created_at=invite.created_at,
                expires_at=invite.expires_at,
            )
        )

    async def lock_invite(self, digest: bytes) -> Invitation | None:
        # Lock the issuing authority before the invitation. Never trust a stale use count.
        issuer = await self.session.scalar(
            select(InviteRow.issuer_id).where(InviteRow.code_hash == digest)
        )
        if issuer is None or not await self.lock_admin(issuer):
            return None
        query = (
            select(InviteRow)
            .where(InviteRow.code_hash == digest, InviteRow.issuer_id == issuer)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        row = await self.session.scalar(query)
        if row is None:
            return None
        return Invitation(
            invite_id=row.id,
            issuer_id=row.issuer_id,
            created_at=row.created_at,
            expires_at=row.expires_at,
            max_uses=row.max_uses,
            uses=row.uses,
            revoked_at=row.revoked_at,
        )

    async def redeem(self, invite_id: UUID, account_id: UUID, redeemed_at: datetime) -> None:
        await self.session.execute(
            update(InviteRow).where(InviteRow.id == invite_id).values(uses=InviteRow.uses + 1)
        )
        self.session.add(
            InviteRedemptionRow(invite_id=invite_id, account_id=account_id, redeemed_at=redeemed_at)
        )

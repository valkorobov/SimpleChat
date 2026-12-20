from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from simplechat.conversations.application.ports.outbound.groups import Invitation, Member
from simplechat.conversations.domain import DirectPair, Role

from .models import BlockRow, ChatRow, GroupInviteRow, MembershipHistoryRow, MembershipRow
from .repository import SqlConversationRepository, blocked, lock_pair


class SqlGroups(SqlConversationRepository):
    async def create(
        self, chat_id: UUID, title: str, description: str | None, now: datetime
    ) -> None:
        await self.session.execute(
            insert(ChatRow).values(
                id=chat_id, kind="group", title=title, description=description, created_at=now
            )
        )

    async def add(
        self, chat_id: UUID, account: UUID, mid: UUID, role: Role, read: int, now: datetime
    ) -> None:
        await self.session.execute(
            insert(MembershipRow).values(
                chat_id=chat_id,
                id=mid,
                account_id=account,
                role=role,
                last_read_seq=read,
                opened_at=now,
            )
        )

    async def remove(self, member: Member, now: datetime) -> None:
        self.session.add(
            MembershipHistoryRow(
                id=member.id,
                account_id=member.account_id,
                chat_id=member.chat_id,
                joined_at=member.opened_at,
                role=member.role,
                left_at=now,
            )
        )
        await self.session.delete(member)

    async def close(self, chat_id: UUID, now: datetime) -> None:
        await self.session.execute(
            update(ChatRow).where(ChatRow.id == chat_id).values(closed_at=now)
        )

    async def rename(self, chat_id: UUID, title: str, description: str | None) -> None:
        await self.session.execute(
            update(ChatRow)
            .where(ChatRow.id == chat_id)
            .values(title=title, description=description)
        )

    async def members(self, chat_id: UUID) -> dict[UUID, Member]:
        rows = await self.session.scalars(
            select(MembershipRow)
            .where(MembershipRow.chat_id == chat_id)
            .order_by(MembershipRow.opened_at, MembershipRow.id)
        )
        return {r.account_id: r for r in rows}

    async def lock(self, chat_id: UUID) -> None:
        await self.session.scalar(select(ChatRow.id).where(ChatRow.id == chat_id).with_for_update())

    async def flush(self) -> None:
        await self.session.flush()

    async def issue(
        self, invite_id: UUID, chat_id: UUID, actor: UUID, target: UUID, expires: datetime
    ) -> Invitation:
        # Expired invitations no longer occupy the partial unique index.
        await self.session.execute(
            update(GroupInviteRow)
            .where(
                GroupInviteRow.chat_id == chat_id,
                GroupInviteRow.recipient_id == target,
                GroupInviteRow.resolved_at.is_(None),
            )
            .values(resolved_at=GroupInviteRow.expires_at)
        )
        invitation = GroupInviteRow(
            id=invite_id, chat_id=chat_id, inviter_id=actor, recipient_id=target, expires_at=expires
        )
        self.session.add(invitation)
        return invitation

    async def invite(self, invite_id: UUID) -> Invitation | None:
        return await self.session.get(GroupInviteRow, invite_id, populate_existing=True)

    async def pending(
        self, now: datetime, *, chat: UUID | None = None, recipient: UUID | None = None
    ) -> list[tuple[Invitation, str]]:
        q = (
            select(GroupInviteRow, ChatRow.title)
            .join(ChatRow)
            .where(
                GroupInviteRow.resolved_at.is_(None),
                GroupInviteRow.expires_at > now,
                ChatRow.closed_at.is_(None),
            )
        )
        if chat is not None:
            q = q.where(GroupInviteRow.chat_id == chat)
        if recipient is not None:
            q = q.where(GroupInviteRow.recipient_id == recipient)
        return [
            (i, title or "")
            for i, title in await self.session.execute(q.order_by(GroupInviteRow.expires_at.desc()))
        ]

    async def cancel(
        self,
        now: datetime,
        *,
        chat: UUID | None = None,
        inviter: UUID | None = None,
        pair: DirectPair | None = None,
    ) -> set[UUID]:
        assert chat or pair
        q = update(GroupInviteRow).where(GroupInviteRow.resolved_at.is_(None))
        if chat:
            q = q.where(GroupInviteRow.chat_id == chat)
        if inviter:
            q = q.where(GroupInviteRow.inviter_id == inviter)
        if pair:
            users = (pair.first, pair.second)
            q = q.where(
                GroupInviteRow.inviter_id.in_(users), GroupInviteRow.recipient_id.in_(users)
            )
        return set(
            await self.session.scalars(
                q.values(resolved_at=now).returning(GroupInviteRow.recipient_id)
            )
        )

    async def lock_pair(self, pair: DirectPair) -> bool:
        await lock_pair(self.session, pair)
        return await blocked(self.session, pair)

    async def block(self, actor: UUID, target: UUID, on: bool, now: datetime) -> None:
        if on:
            await self.session.execute(
                pg_insert(BlockRow)
                .values(blocker_id=actor, blocked_id=target, created_at=now)
                .on_conflict_do_nothing()
            )
        else:
            await self.session.execute(
                delete(BlockRow).where(BlockRow.blocker_id == actor, BlockRow.blocked_id == target)
            )

    async def blocks(self, actor: UUID) -> set[UUID]:
        return set(
            await self.session.scalars(
                select(BlockRow.blocked_id).where(BlockRow.blocker_id == actor)
            )
        )

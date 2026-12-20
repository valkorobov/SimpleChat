from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import Select, case, insert, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from simplechat.conversations.application.ports.inbound import Access
from simplechat.conversations.domain import DirectEntry, DirectPair
from simplechat.conversations.infrastructure.persistence.models import (
    ChatRow,
    DirectChatRow,
    MembershipRow,
)


def _entries(account_id: UUID) -> Select[tuple[UUID, UUID, UUID, datetime, int, int]]:
    peer_id = case(
        (DirectChatRow.first_account_id == account_id, DirectChatRow.second_account_id),
        else_=DirectChatRow.first_account_id,
    )
    return (
        select(
            ChatRow.id,
            MembershipRow.id,
            peer_id,
            ChatRow.created_at,
            ChatRow.last_event_seq,
            MembershipRow.last_read_seq,
        )
        .select_from(ChatRow)
        .join(DirectChatRow, DirectChatRow.chat_id == ChatRow.id)
        .join(MembershipRow, MembershipRow.chat_id == ChatRow.id)
        .where(MembershipRow.account_id == account_id)
    )


@dataclass(slots=True)
class SqlConversationRepository:
    session: AsyncSession

    async def open_direct(
        self,
        pair: DirectPair,
        actor_id: UUID,
        chat_id: UUID,
        first_membership_id: UUID,
        second_membership_id: UUID,
        now: datetime,
    ) -> DirectEntry:
        # A concurrent loser waits on the pair constraint, then reads the winner
        # in a fresh READ COMMITTED statement. It never creates an orphan chat.
        claimed = await self.session.scalar(
            pg_insert(DirectChatRow)
            .values(chat_id=chat_id, first_account_id=pair.first, second_account_id=pair.second)
            .on_conflict_do_nothing(
                index_elements=[DirectChatRow.first_account_id, DirectChatRow.second_account_id]
            )
            .returning(DirectChatRow.chat_id)
        )
        if claimed is not None:
            await self.session.execute(
                insert(ChatRow).values(id=chat_id, kind="direct", created_at=now)
            )
            members = ((pair.first, first_membership_id), (pair.second, second_membership_id))
            await self.session.execute(
                insert(MembershipRow),
                [
                    {
                        "id": membership_id,
                        "account_id": account_id,
                        "chat_id": chat_id,
                        "opened_at": now if account_id == actor_id else None,
                    }
                    for account_id, membership_id in members
                ],
            )
        else:
            chat_id = (
                await self.session.execute(
                    select(DirectChatRow.chat_id).where(
                        DirectChatRow.first_account_id == pair.first,
                        DirectChatRow.second_account_id == pair.second,
                    )
                )
            ).scalar_one()
            await self.session.execute(
                update(MembershipRow)
                .where(
                    MembershipRow.chat_id == chat_id,
                    MembershipRow.account_id == actor_id,
                    MembershipRow.opened_at.is_(None),
                )
                .values(opened_at=now)
            )
        query = _entries(actor_id).where(ChatRow.id == chat_id).with_for_update(of=ChatRow)
        row = (await self.session.execute(query)).one()
        return DirectEntry(*row._tuple())

    async def entries(self, account_id: UUID) -> list[DirectEntry]:
        # In a direct chat the first event is the first message. Merely looking
        # up a profile must not make an empty chat appear for the recipient.
        query = _entries(account_id).where(
            or_(MembershipRow.opened_at.is_not(None), ChatRow.last_event_seq > 0)
        )
        return [DirectEntry(*row._tuple()) for row in await self.session.execute(query)]

    async def access(self, account_id: UUID, chat_id: UUID, *, lock: bool) -> Access | None:
        query = (
            select(MembershipRow.id, ChatRow.last_event_seq)
            .join(ChatRow, ChatRow.id == MembershipRow.chat_id)
            .where(MembershipRow.account_id == account_id, MembershipRow.chat_id == chat_id)
        )
        if lock:
            query = query.with_for_update(of=ChatRow)
        row = (await self.session.execute(query)).one_or_none()
        return Access(*row._tuple()) if row else None

    async def read_through(self, membership_id: UUID, seq: int) -> tuple[int, bool]:
        updated = await self.session.scalar(
            update(MembershipRow)
            .where(MembershipRow.id == membership_id, MembershipRow.last_read_seq < seq)
            .values(last_read_seq=seq)
            .returning(MembershipRow.last_read_seq)
        )
        if updated is not None:
            return updated, True
        query = select(MembershipRow.last_read_seq).where(MembershipRow.id == membership_id)
        return (await self.session.execute(query)).scalar_one(), False

    async def advance(self, chat_id: UUID) -> int:
        query = (
            update(ChatRow)
            .where(ChatRow.id == chat_id)
            .values(last_event_seq=ChatRow.last_event_seq + 1)
            .returning(ChatRow.last_event_seq)
        )
        return (await self.session.execute(query)).scalar_one()

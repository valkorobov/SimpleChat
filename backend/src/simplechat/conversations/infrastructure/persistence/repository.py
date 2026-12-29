from dataclasses import dataclass
from datetime import datetime
from itertools import batched
from uuid import UUID

from sqlalchemy import (
    Select,
    and_,
    bindparam,
    case,
    exists,
    func,
    insert,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from simplechat.conversations.application.ports.inbound import Access, SnapshotEntry
from simplechat.conversations.domain import DirectEntry, DirectPair, ReadSpan
from simplechat.conversations.infrastructure.persistence.models import (
    BlockRow,
    ChatRow,
    DirectChatRow,
    MembershipRow,
    ReadReceiptRow,
)
from simplechat.shared.errors import AppError

# Match lock_pair's sorted UUIDs and seed. The query locks nothing for groups
# or saved chats, and always finishes before the chat row is locked.
_LOCK_DIRECT = text("""
    SELECT pg_advisory_xact_lock(
        hashtextextended(first_account_id::text || ':' || second_account_id::text, 0)
    ) FROM direct_chats WHERE chat_id = :chat
""")
_LOCK_CHAT = text("SELECT id FROM chats WHERE id = :chat FOR UPDATE")
_ACCESS = text("""
    SELECT m.id, c.last_event_seq, m.role, c.kind, m.last_read_seq,
           EXISTS (
              SELECT FROM user_blocks b
              WHERE (b.blocker_id = d.first_account_id AND b.blocked_id = d.second_account_id)
                 OR (b.blocker_id = d.second_account_id AND b.blocked_id = d.first_account_id)
           ) AS blocked
    FROM memberships m
    JOIN chats c ON c.id = m.chat_id
    LEFT JOIN direct_chats d ON d.chat_id = c.id
    WHERE m.account_id = :actor AND m.chat_id = :chat AND c.closed_at IS NULL
      AND (c.saved_owner_id IS NULL OR c.saved_owner_id = :actor)
""")
_ADVANCE = (
    update(ChatRow)
    .where(ChatRow.id == bindparam("chat"))
    .values(last_event_seq=ChatRow.last_event_seq + 1)
    .returning(ChatRow.last_event_seq)
)
# A new message always holds the chat lock. Write both changes directly,
# without ORM state synchronization for the already-authorized chat.
_ADVANCE_AND_REVEAL = text("""
    WITH reveal AS (
        UPDATE memberships SET hidden = false WHERE chat_id = :chat AND hidden
    )
    UPDATE chats SET last_event_seq = last_event_seq + 1
    WHERE id = :chat RETURNING last_event_seq
""")


async def lock_pair(session: AsyncSession, pair: DirectPair) -> None:
    # Pair operations lock before any chat or invite row. Collisions only serialize two pairs.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:pair, 0))"),
        {"pair": f"{pair.first}:{pair.second}"},
    )


async def blocked(session: AsyncSession, pair: DirectPair) -> bool:
    users = (pair.first, pair.second)
    return bool(
        await session.scalar(
            select(exists().where(BlockRow.blocker_id.in_(users), BlockRow.blocked_id.in_(users)))
        )
    )


def _entries(
    account_id: UUID,
) -> Select[tuple[ChatRow, MembershipRow, UUID, int, bool, bool, ReadReceiptRow]]:
    peer_id = case(
        (DirectChatRow.first_account_id == account_id, DirectChatRow.second_account_id),
        else_=DirectChatRow.first_account_id,
    )
    count = (
        select(func.count())
        .select_from(MembershipRow)
        .where(MembershipRow.chat_id == ChatRow.id)
        .correlate(ChatRow)
        .scalar_subquery()
    )
    return (
        select(
            ChatRow,
            MembershipRow,
            peer_id.label("peer_id"),
            count.label("members_count"),
            exists()
            .where(BlockRow.blocker_id == account_id, BlockRow.blocked_id == peer_id)
            .label("blocked_by_me"),
            exists()
            .where(BlockRow.blocker_id == peer_id, BlockRow.blocked_id == account_id)
            .label("blocked_by_peer"),
            ReadReceiptRow,
        )
        .select_from(ChatRow)
        .outerjoin(DirectChatRow, DirectChatRow.chat_id == ChatRow.id)
        .join(MembershipRow, MembershipRow.chat_id == ChatRow.id)
        .outerjoin(
            ReadReceiptRow,
            and_(ReadReceiptRow.chat_id == ChatRow.id, ReadReceiptRow.sender_id == account_id),
        )
        .where(
            MembershipRow.account_id == account_id,
            ChatRow.closed_at.is_(None),
            or_(ChatRow.saved_owner_id.is_(None), ChatRow.saved_owner_id == account_id),
        )
    )


def _visible_entries(
    account_id: UUID,
) -> Select[tuple[ChatRow, MembershipRow, UUID, int, bool, bool, ReadReceiptRow]]:
    # In a direct chat the first event is the first message. Merely looking
    # up a profile must not make an empty chat appear for the recipient.
    return _entries(account_id).where(
        or_(MembershipRow.opened_at.is_not(None), ChatRow.last_event_seq > 0)
    )


def _spans(spans: list[Range[int]] | None) -> tuple[ReadSpan, ...]:
    if not spans:
        return ()
    return tuple(
        ReadSpan(span.lower, span.upper)
        for span in spans
        if span.lower is not None and span.upper is not None
    )


def _entry(
    chat: ChatRow,
    member: MembershipRow,
    peer_id: UUID | None,
    count: int,
    mine: bool,
    theirs: bool,
    receipts: ReadReceiptRow | None,
) -> DirectEntry:
    return DirectEntry(
        chat.id,
        member.id,
        peer_id,
        chat.created_at,
        chat.last_event_seq,
        member.last_read_seq,
        chat.title,
        chat.description,
        count,
        member.role,
        member.pinned_at,
        member.archived,
        member.hidden,
        member.muted,
        mine,
        theirs,
        _spans(receipts.spans) if receipts else (),
        saved=chat.kind == "saved",
    )


@dataclass(slots=True)
class SqlConversationRepository:
    session: AsyncSession

    async def open_saved(
        self, actor: UUID, chat: UUID, membership: UUID, now: datetime, *, create: bool
    ) -> tuple[DirectEntry, bool]:
        created = False
        if create:
            claimed = await self.session.scalar(
                pg_insert(ChatRow)
                .values(id=chat, kind="saved", saved_owner_id=actor, created_at=now)
                .on_conflict_do_nothing(
                    index_elements=[ChatRow.saved_owner_id],
                    index_where=ChatRow.saved_owner_id.is_not(None),
                )
                .returning(ChatRow.id)
            )
            if claimed is not None:
                await self.session.execute(
                    insert(MembershipRow).values(
                        id=membership, account_id=actor, chat_id=chat, opened_at=now
                    )
                )
                created = True

        # A concurrent creator commits both rows before ON CONFLICT returns.
        query = _entries(actor).where(ChatRow.saved_owner_id == actor).with_for_update(of=ChatRow)
        row = (await self.session.execute(query)).one_or_none()
        if row is None:
            raise AppError(
                "saved_disabled" if not create else "chat_not_found", 403 if not create else 404
            )
        return _entry(*row._tuple()), created

    async def open_direct(
        self,
        pair: DirectPair,
        actor_id: UUID,
        chat_id: UUID,
        first_membership_id: UUID,
        second_membership_id: UUID,
        now: datetime,
    ) -> DirectEntry:
        await lock_pair(self.session, pair)
        if await blocked(self.session, pair):
            raise AppError("blocked", 403)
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
                    or_(MembershipRow.opened_at.is_(None), MembershipRow.hidden),
                )
                .values(opened_at=now, hidden=False)
            )
        query = _entries(actor_id).where(ChatRow.id == chat_id).with_for_update(of=ChatRow)
        row = (await self.session.execute(query)).one()
        return _entry(*row._tuple())

    async def entries(self, account_id: UUID) -> list[DirectEntry]:
        rows = await self.session.execute(_visible_entries(account_id))
        return [_entry(*row._tuple()) for row in rows]

    async def snapshot_entries(self, account_id: UUID) -> list[SnapshotEntry]:
        # Keep the visibility predicates, both block checks and the membership
        # count shared with v1. Select scalars to avoid materializing ORM objects.
        statement = _visible_entries(account_id)
        fields = statement.selected_columns
        query = statement.with_only_columns(
            ChatRow.id.label("chat_id"),
            MembershipRow.id.label("membership_id"),
            fields.peer_id,
            ChatRow.created_at,
            ChatRow.last_event_seq,
            MembershipRow.last_read_seq,
            ChatRow.title,
            ChatRow.description,
            fields.members_count,
            MembershipRow.role,
            MembershipRow.pinned_at,
            MembershipRow.archived,
            MembershipRow.hidden,
            MembershipRow.muted,
            fields.blocked_by_me,
            fields.blocked_by_peer,
            ReadReceiptRow.spans.label("read_receipts"),
            (ChatRow.kind == "saved").label("saved"),
        )
        return [
            SnapshotEntry._make((*columns, _spans(spans), saved))
            for *columns, spans, saved in await self.session.execute(query)
        ]

    async def access(self, account_id: UUID, chat_id: UUID, *, lock: bool) -> Access | None:
        # Text statements do not trigger the ORM's implicit flush.
        await self.session.flush()
        # Re-read membership *after* obtaining the chat lock: a joined FOR UPDATE
        # can otherwise return the pre-expulsion membership from the old snapshot.
        if lock:
            await self.session.execute(_LOCK_DIRECT, {"chat": chat_id})
            await self.session.execute(_LOCK_CHAT, {"chat": chat_id})
        row = (
            await self.session.execute(_ACCESS, {"chat": chat_id, "actor": account_id})
        ).one_or_none()
        if row is None:
            return None
        return Access(
            row.id,
            row.last_event_seq,
            row.role,
            row.kind == "group",
            row.blocked,
            row.last_read_seq,
            saved=row.kind == "saved",
        )

    async def readers(self, chat_id: UUID) -> set[UUID]:
        query = (
            select(MembershipRow.account_id)
            .join(ChatRow, ChatRow.id == MembershipRow.chat_id)
            .where(
                MembershipRow.chat_id == chat_id,
                ChatRow.closed_at.is_(None),
                or_(
                    ChatRow.saved_owner_id.is_(None),
                    ChatRow.saved_owner_id == MembershipRow.account_id,
                ),
            )
        )
        return set(await self.session.scalars(query))

    def _visible_peers(self, account_id: UUID) -> Select[tuple[UUID, UUID]]:
        # A direct chat gets its first event only on send. Merely opening a
        # profile or sharing a group must never grant access to presence.
        pair = DirectChatRow
        peer = case(
            (pair.first_account_id == account_id, pair.second_account_id),
            else_=pair.first_account_id,
        )
        query = (
            select(ChatRow.id, peer)
            .join(pair, pair.chat_id == ChatRow.id)
            .join(MembershipRow, MembershipRow.chat_id == ChatRow.id)
            .where(
                MembershipRow.account_id == account_id,
                ChatRow.closed_at.is_(None),
                ChatRow.last_event_seq > 0,
                ~exists().where(BlockRow.blocker_id == account_id, BlockRow.blocked_id == peer),
                ~exists().where(BlockRow.blocker_id == peer, BlockRow.blocked_id == account_id),
            )
        )
        return query

    async def presence_peers(self, account_id: UUID) -> dict[UUID, UUID]:
        return dict(
            (chat, peer)
            for chat, peer in await self.session.execute(self._visible_peers(account_id))
        )

    async def typing_peer(
        self, account_id: UUID, chat_id: UUID, membership_id: UUID
    ) -> UUID | None:
        peer = aliased(MembershipRow)
        pair = DirectChatRow
        query = self._visible_peers(account_id).where(
            ChatRow.id == chat_id,
            MembershipRow.id == membership_id,
            or_(pair.first_account_id == account_id, pair.second_account_id == account_id),
            exists().where(
                peer.chat_id == chat_id,
                peer.account_id != account_id,
                or_(
                    peer.account_id == pair.first_account_id,
                    peer.account_id == pair.second_account_id,
                ),
            ),
        )
        row = (await self.session.execute(query)).one_or_none()
        return row[1] if row else None

    async def avatar_viewers(self, account_id: UUID) -> set[UUID]:
        # A profile change must not disclose an unopened, empty direct chat.
        shared = select(MembershipRow.chat_id).where(MembershipRow.account_id == account_id)
        query = (
            select(MembershipRow.account_id)
            .distinct()
            .join(ChatRow, ChatRow.id == MembershipRow.chat_id)
            .where(
                ChatRow.closed_at.is_(None),
                ChatRow.id.in_(shared),
                or_(MembershipRow.opened_at.is_not(None), ChatRow.last_event_seq > 0),
            )
        )
        return set(await self.session.scalars(query))

    async def roles(self, chat_id: UUID) -> dict[UUID, str]:
        query = select(MembershipRow.account_id, MembershipRow.role).where(
            MembershipRow.chat_id == chat_id
        )
        return {key: role for key, role in await self.session.execute(query)}

    async def entry(self, actor: UUID, chat_id: UUID) -> DirectEntry:
        row = (await self.session.execute(_entries(actor).where(ChatRow.id == chat_id))).one()
        return _entry(*row._tuple())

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

    async def record_receipts(self, chat_id: UUID, spans: dict[UUID, list[ReadSpan]]) -> set[UUID]:
        # Store cursor steps [after, through), i.e. created_seq - 1. This also
        # handles BIGINT_MAX without needing an exclusive upper bound of MAX + 1.
        # A long backlog can include authors who have since left the group.
        changed: set[UUID] = set()
        for batch in batched(spans.items(), 500, strict=False):
            insert_spans = pg_insert(ReadReceiptRow).values(
                [
                    {
                        "chat_id": chat_id,
                        "sender_id": sender,
                        "spans": [Range(span.after_seq, span.through_seq) for span in ranges],
                    }
                    for sender, ranges in batch
                ]
            )
            existing, incoming = ReadReceiptRow.spans, insert_spans.excluded.spans
            written = (
                insert_spans.on_conflict_do_update(
                    index_elements=[ReadReceiptRow.chat_id, ReadReceiptRow.sender_id],
                    set_={"spans": existing + incoming},
                    where=~existing.contains(incoming),
                )
                .returning(ReadReceiptRow.sender_id)
                .cte()
            )
            # Only current members may receive a hint, and only on a first read.
            eligible = (
                select(written.c.sender_id)
                .join(MembershipRow, MembershipRow.account_id == written.c.sender_id)
                .where(MembershipRow.chat_id == chat_id)
            )
            changed.update(await self.session.scalars(eligible))
        return changed

    async def advance(self, chat_id: UUID, *, reveal: bool = False) -> int:
        if reveal:
            await self.session.flush()
            return int(
                (await self.session.execute(_ADVANCE_AND_REVEAL, {"chat": chat_id})).scalar_one()
            )
        return (await self.session.execute(_ADVANCE, {"chat": chat_id})).scalar_one()

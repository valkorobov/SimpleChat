from itertools import batched
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Uuid,
    bindparam,
    column,
    delete,
    func,
    literal,
    select,
    text,
    true,
    update,
    values,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession

from simplechat.messaging.application.ports.inbound import PREVIEW_LENGTH, Preview
from simplechat.messaging.application.ports.outbound import Submission, SubmissionCollision
from simplechat.messaging.domain import Mention, Reaction, TextMessage

from .models import MessageRow, ReactionRow

# PostgreSQL's dialect-specific ON CONFLICT insert has no SQLAlchemy cache key.
# Keep one cacheable statement and bind all message data, including JSON, per call.
_ADD = text("""
    INSERT INTO messages (
        id, chat_id, sender_id, client_message_id, submission_digest, reply_to_message_id,
        forward_author, origin_chat, origin_message, origin_title, kind, asset_id,
        sticker_id, text, mentions, created_seq, updated_seq, content_version, created_at
    ) VALUES (
        :id, :chat_id, :sender_id, :client_message_id, :submission_digest, :reply_to_message_id,
        :forward_author, :origin_chat, :origin_message, :origin_title, :kind, :asset_id,
        :sticker_id, :text, :mentions, :created_seq, :updated_seq, :content_version, :created_at
    ) ON CONFLICT (sender_id, client_message_id) DO NOTHING RETURNING id
""").bindparams(bindparam("mentions", type_=JSONB))


def _mentions(message: TextMessage) -> list[dict[str, str | int]]:
    return [
        {"account_id": str(m.account_id), "start": m.start, "end": m.end} for m in message.mentions
    ]


def _message(row: MessageRow) -> TextMessage:
    return TextMessage(
        message_id=row.id,
        chat_id=row.chat_id,
        sender_id=row.sender_id,
        client_message_id=row.client_message_id,
        reply_to_message_id=row.reply_to_message_id,
        text=row.text,
        forward_author=row.forward_author,
        origin_chat=row.origin_chat,
        origin_message=row.origin_message,
        origin_title=row.origin_title,
        kind=row.kind,
        asset_id=row.asset_id,
        sticker_id=row.sticker_id,
        created_at=row.created_at,
        created_seq=row.created_seq,
        updated_seq=row.updated_seq,
        content_version=row.content_version,
        edited_at=row.edited_at,
        deleted_at=row.deleted_at,
        mentions=tuple(
            Mention(UUID(str(m["account_id"])), int(m["start"]), int(m["end"]))
            for m in row.mentions
        ),
    )


def submission_from_row(row: MessageRow | None) -> Submission | None:
    return Submission(_message(row), row.submission_digest) if row is not None else None


class SqlMessageStore:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def locate(self, identifier: UUID) -> UUID | None:
        query = select(MessageRow.chat_id).where(MessageRow.id == identifier)
        return (await self.session.execute(query)).scalar_one_or_none()

    async def reactions(self, actor: UUID, ids: set[UUID]) -> dict[UUID, tuple[Reaction, ...]]:
        query = (
            select(
                ReactionRow.message_id,
                ReactionRow.emoji_id,
                func.count(),
                func.bool_or(ReactionRow.account_id == actor),
            )
            .where(ReactionRow.message_id.in_(ids))
            .group_by(ReactionRow.message_id, ReactionRow.emoji_id)
            .order_by(ReactionRow.emoji_id)
        )
        result: dict[UUID, list[Reaction]] = {}
        for identifier, emoji, count, mine in await self.session.execute(query):
            result.setdefault(identifier, []).append(Reaction(emoji, count, mine))
        return {key: tuple(items) for key, items in result.items()}

    async def react(self, actor: UUID, identifier: UUID, emoji: str, on: bool) -> bool:
        if on:
            add = (
                insert(ReactionRow)
                .values(message_id=identifier, account_id=actor, emoji_id=emoji)
                .on_conflict_do_nothing()
                .returning(ReactionRow.message_id)
            )
            return await self.session.scalar(add) is not None
        remove = (
            delete(ReactionRow)
            .where(
                ReactionRow.message_id == identifier,
                ReactionRow.account_id == actor,
                ReactionRow.emoji_id == emoji,
            )
            .returning(ReactionRow.message_id)
        )
        return await self.session.scalar(remove) is not None

    async def save(self, message: TextMessage, actor: UUID, mid: UUID) -> None:
        statement = (
            update(MessageRow)
            .where(MessageRow.id == message.message_id)
            .values(
                text=message.text,
                mentions=_mentions(message),
                content_version=message.content_version,
                updated_seq=message.updated_seq,
                edited_at=message.edited_at,
            )
        )
        if message.deleted_at:
            statement = statement.values(
                forward_author=None,
                origin_chat=None,
                origin_message=None,
                origin_title=None,
                deleted_at=message.deleted_at,
                deleted_by=actor,
                deleted_membership_id=mid,
                reply_to_message_id=None,
                asset_id=None,
                sticker_id=None,
            )
            await self.session.execute(
                delete(ReactionRow).where(ReactionRow.message_id == message.message_id)
            )
        await self.session.execute(statement)

    async def find(self, sender_id: UUID, client_message_id: UUID) -> Submission | None:
        row = await self.session.scalar(
            select(MessageRow).where(
                MessageRow.sender_id == sender_id,
                MessageRow.client_message_id == client_message_id,
            )
        )
        return submission_from_row(row)

    async def add(self, submission: Submission) -> None:
        message = submission.message
        created = await self.session.scalar(
            _ADD,
            dict(
                id=message.message_id,
                chat_id=message.chat_id,
                sender_id=message.sender_id,
                client_message_id=message.client_message_id,
                submission_digest=submission.digest,
                reply_to_message_id=message.reply_to_message_id,
                forward_author=message.forward_author,
                origin_chat=message.origin_chat,
                origin_message=message.origin_message,
                origin_title=message.origin_title,
                kind=message.kind,
                asset_id=message.asset_id,
                sticker_id=message.sticker_id,
                text=message.text,
                mentions=_mentions(message),
                created_seq=message.created_seq,
                updated_seq=message.updated_seq,
                content_version=message.content_version,
                created_at=message.created_at,
            ),
        )
        if created is None:
            raise SubmissionCollision

    async def latest(self, chat_id: UUID, before: int | None, count: int) -> list[TextMessage]:
        statement = select(MessageRow).where(MessageRow.chat_id == chat_id)
        if before is not None:
            statement = statement.where(MessageRow.created_seq < before)
        rows = await self.session.scalars(
            statement.order_by(MessageRow.created_seq.desc()).limit(count)
        )
        return [_message(row) for row in rows]

    async def following(self, chat_id: UUID, after: int, limit: int) -> list[TextMessage]:
        rows = await self.session.scalars(
            select(MessageRow)
            .where(MessageRow.chat_id == chat_id, MessageRow.created_seq > after)
            .order_by(MessageRow.created_seq)
            .limit(limit)
        )
        return [_message(row) for row in rows]

    async def by_ids(self, chat_id: UUID, message_ids: set[UUID]) -> dict[UUID, TextMessage]:
        rows = await self.session.scalars(
            select(MessageRow).where(MessageRow.chat_id == chat_id, MessageRow.id.in_(message_ids))
        )
        return {row.id: _message(row) for row in rows}

    async def has_message(self, chat_id: UUID, created_seq: int) -> bool:
        query = select(MessageRow.id).where(
            MessageRow.chat_id == chat_id, MessageRow.created_seq == created_seq
        )
        return await self.session.scalar(query) is not None

    async def receipt_spans(
        self, chat_id: UUID, reader: UUID, after: int, through: int
    ) -> dict[UUID, list[tuple[int, int]]]:
        # A tombstone splits an author's run. Reading a screen in one go must
        # produce the same receipts as advancing one message at a time.
        seq = MessageRow.created_seq
        sender = MessageRow.sender_id
        deleted = MessageRow.deleted_at
        covered = (
            select(
                sender,
                seq,
                deleted,
                func.max(seq)
                .filter(deleted.is_not(None))
                .over(partition_by=sender, order_by=seq)
                .label("last_deleted"),
            )
            .where(
                MessageRow.chat_id == chat_id,
                seq > after,
                seq <= through,
                sender != reader,
            )
            .subquery()
        )
        # Anchor the first run to that author's preceding message, never to
        # another account's cursor. Consecutive reads then merge across authors.
        previous = (
            select(seq)
            .where(MessageRow.chat_id == chat_id, sender == covered.c.sender_id, seq <= after)
            .order_by(seq.desc())
            .limit(1)
            .scalar_subquery()
        )
        query = (
            select(
                covered.c.sender_id,
                func.coalesce(covered.c.last_deleted, previous, 0),
                func.max(covered.c.created_seq),
            )
            .where(covered.c.deleted_at.is_(None))
            .group_by(covered.c.sender_id, covered.c.last_deleted)
        )
        result: dict[UUID, list[tuple[int, int]]] = {}
        for author, start, end in await self.session.execute(query):
            result.setdefault(author, []).append((start, end))
        return result

    async def previews(
        self, account_id: UUID, positions: dict[UUID, int], *, include_unread: bool = True
    ) -> dict[UUID, Preview]:
        # Bound the number of bind parameters. Read only the supplied memberships,
        # using (chat_id, created_seq) for both the last row and the unread range.
        result: dict[UUID, Preview] = {}
        for batch in batched(positions.items(), 500, strict=False):
            cursors = values(
                column("chat_id", Uuid()),
                column("read_seq", BigInteger()),
                name="cursors",
            ).data(list(batch))
            last = (
                select(
                    MessageRow.id,
                    MessageRow.sender_id,
                    MessageRow.kind,
                    func.left(MessageRow.text, PREVIEW_LENGTH).label("text"),
                    MessageRow.created_at,
                    MessageRow.deleted_at,
                    MessageRow.created_seq,
                )
                .where(MessageRow.chat_id == cursors.c.chat_id)
                .order_by(MessageRow.created_seq.desc())
                .limit(1)
                .correlate(cursors)
                .lateral("last_message")
            )
            unread = (
                select(func.count())
                .select_from(MessageRow)
                .where(
                    MessageRow.chat_id == cursors.c.chat_id,
                    MessageRow.created_seq > cursors.c.read_seq,
                    MessageRow.sender_id != account_id,
                    MessageRow.deleted_at.is_(None),
                )
                .correlate(cursors)
                .scalar_subquery()
            )
            # Omit the correlated range scan entirely for confirmed Inbox versions.
            count = unread if include_unread else literal(0)
            query = select(cursors.c.chat_id, last, count.label("unread_count")).select_from(
                cursors.join(last, true())
            )
            for row in await self.session.execute(query):
                result[row.chat_id] = Preview(
                    message_id=row.id,
                    sender_id=row.sender_id,
                    text=row.text
                    if row.deleted_at or row.text
                    else {
                        "photo": "Фото",
                        "file": "Файл",
                        "video": "Видео",
                        "voice": "Голосовое сообщение",
                        "sticker": "Стикер",
                    }.get(row.kind, ""),
                    created_at=row.created_at,
                    created_seq=row.created_seq,
                    unread_count=row.unread_count,
                    deleted_at=row.deleted_at,
                )
        return result

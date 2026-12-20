from itertools import batched
from uuid import UUID

from sqlalchemy import BigInteger, Uuid, column, func, select, true, values
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from simplechat.messaging.application.ports.inbound import PREVIEW_LENGTH, Preview
from simplechat.messaging.application.ports.outbound import Submission, SubmissionCollision
from simplechat.messaging.domain import TextMessage

from .models import MessageRow


def _message(row: MessageRow) -> TextMessage:
    return TextMessage(
        message_id=row.id,
        chat_id=row.chat_id,
        sender_id=row.sender_id,
        client_message_id=row.client_message_id,
        text=row.text,
        created_at=row.created_at,
        created_seq=row.created_seq,
        updated_seq=row.updated_seq,
        content_version=row.content_version,
    )


class SqlMessageStore:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def find(self, sender_id: UUID, client_message_id: UUID) -> Submission | None:
        row = await self.session.scalar(
            select(MessageRow).where(
                MessageRow.sender_id == sender_id,
                MessageRow.client_message_id == client_message_id,
            )
        )
        return Submission(_message(row), row.submission_digest) if row is not None else None

    async def add(self, submission: Submission) -> None:
        message = submission.message
        statement = (
            insert(MessageRow)
            .values(
                id=message.message_id,
                chat_id=message.chat_id,
                sender_id=message.sender_id,
                client_message_id=message.client_message_id,
                submission_digest=submission.digest,
                kind="text",
                text=message.text,
                created_seq=message.created_seq,
                updated_seq=message.updated_seq,
                content_version=message.content_version,
                created_at=message.created_at,
            )
            .on_conflict_do_nothing(
                index_elements=[MessageRow.sender_id, MessageRow.client_message_id]
            )
            .returning(MessageRow.id)
        )
        if await self.session.scalar(statement) is None:
            raise SubmissionCollision

    async def latest(self, chat_id: UUID, before: int | None, count: int) -> list[TextMessage]:
        statement = select(MessageRow).where(MessageRow.chat_id == chat_id)
        if before is not None:
            statement = statement.where(MessageRow.created_seq < before)
        rows = await self.session.scalars(
            statement.order_by(MessageRow.created_seq.desc()).limit(count)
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

    async def previews(self, account_id: UUID, positions: dict[UUID, int]) -> dict[UUID, Preview]:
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
                    func.left(MessageRow.text, PREVIEW_LENGTH).label("text"),
                    MessageRow.created_at,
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
                )
                .correlate(cursors)
                .scalar_subquery()
            )
            query = select(cursors.c.chat_id, last, unread.label("unread_count")).select_from(
                cursors.join(last, true())
            )
            for row in await self.session.execute(query):
                result[row.chat_id] = Preview(
                    message_id=row.id,
                    sender_id=row.sender_id,
                    text=row.text,
                    created_at=row.created_at,
                    created_seq=row.created_seq,
                    unread_count=row.unread_count,
                )
        return result

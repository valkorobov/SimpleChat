"""Coordinate forwarding inside Chat's database. Media alone accesses object storage."""

from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import and_, bindparam, func, literal, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from simplechat.conversations.domain import DirectPair
from simplechat.conversations.infrastructure.persistence.models import (
    ChatRow,
    DirectChatRow,
    MembershipRow,
)
from simplechat.conversations.infrastructure.persistence.repository import lock_pair
from simplechat.media.infrastructure.persistence.models import AssetRow
from simplechat.messaging.application.ports.inbound import ForwardMessage, ForwardOrigin
from simplechat.messaging.application.ports.outbound import Submission
from simplechat.messaging.infrastructure.persistence.models import MessageRow
from simplechat.messaging.infrastructure.persistence.repository import submission_from_row
from simplechat.shared.errors import AppError
from simplechat.shared.runtime import SystemClock

COPY_TTL = timedelta(minutes=15)

_LOCK_KEY = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 1))")
# Read both unique keys after acquiring the lock. The single-row anchor keeps
# pending copies visible even when the corresponding message does not exist yet.
_SUBMISSION = (
    select(MessageRow, AssetRow.forward_digest)
    .select_from(select(literal(1)).subquery())
    .outerjoin(
        MessageRow,
        and_(
            MessageRow.sender_id == bindparam("actor"),
            MessageRow.client_message_id == bindparam("key"),
        ),
    )
    .outerjoin(
        AssetRow,
        and_(AssetRow.owner_id == bindparam("actor"), AssetRow.forward_key == bindparam("key")),
    )
)


class ForwardStore:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def lock_chats(self, cmd: ForwardMessage) -> str | None:
        ids = [cmd.chat_id, cmd.source_chat_id]
        direct = DirectChatRow
        pairs = await self.session.scalars(
            select(direct)
            .where(direct.chat_id.in_(ids))
            .order_by(direct.first_account_id, direct.second_account_id)
        )
        for pair in pairs:
            await lock_pair(self.session, DirectPair(pair.first_account_id, pair.second_account_id))
        rows = await self.session.execute(
            select(ChatRow.id, ChatRow.title)
            .where(ChatRow.id.in_(ids))
            .order_by(ChatRow.id)
            .with_for_update()
        )
        return {key: title for key, title in rows}.get(cmd.source_chat_id)

    async def reserve(self, actor: UUID, key: UUID, digest: bytes) -> Submission | None:
        # All message kinds share one idempotency namespace, including in-flight copies.
        await self.session.execute(_LOCK_KEY, {"key": f"{actor}:{key}"})
        message, existing = (
            await self.session.execute(_SUBMISSION, {"actor": actor, "key": key})
        ).one()
        if existing is not None and existing != digest:
            raise AppError("idempotency_conflict", 409)
        return submission_from_row(message)

    async def origins(self, actor: UUID, chat: UUID, copies: set[UUID]) -> list[ForwardOrigin]:
        original = aliased(MessageRow)
        row = MessageRow
        query = (
            select(row.id, row.origin_title, ChatRow.id, MembershipRow.id, original.id)
            .select_from(row)
            .join(ChatRow, ChatRow.id == row.origin_chat)
            .join(MembershipRow, MembershipRow.chat_id == ChatRow.id)
            .outerjoin(
                original,
                and_(
                    original.id == row.origin_message,
                    original.chat_id == ChatRow.id,
                    original.deleted_at.is_(None),
                ),
            )
            .where(
                row.id.in_(copies),
                row.chat_id == chat,
                row.deleted_at.is_(None),
                MembershipRow.account_id == actor,
                ChatRow.closed_at.is_(None),
                ChatRow.kind == "group",
            )
        )
        return [ForwardOrigin(*result) for result in await self.session.execute(query)]

    async def copy(
        self, cmd: ForwardMessage, source: UUID, digest: bytes, message: UUID
    ) -> UUID | None:
        now = SystemClock().now()
        actor = cmd.account_id
        a = AssetRow
        row = await self.session.scalar(
            select(a)
            .where(a.owner_id == actor, a.forward_key == cmd.client_message_id)
            .with_for_update()
        )
        if row:
            if row.status not in ("ready", "processing") or row.created_at <= now - COPY_TTL:
                raise AppError("forward_copy_failed", 409)
            if row.copy_from != source or row.forward_digest != digest:
                raise AppError("idempotency_conflict", 409)
            if row.status == "processing":
                return None
            row.status = "attached"
            row.message_id = message
            row.copy_from = None
            row.forward_digest = None
            row.forward_key = None
            await self.session.flush()
            return row.id

        item = await self.session.get(a, source)
        if (
            not item
            or item.status != "attached"
            or item.message_id != cmd.source_message_id
            or item.chat_id != cmd.source_chat_id
            or not item.content_size
        ):
            raise AppError("message_not_found", 404)
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:actor, 2))"), {"actor": str(actor)}
        )
        count, total = (
            await self.session.execute(
                select(func.count(), func.coalesce(func.sum(a.content_size), 0)).where(
                    a.owner_id == actor,
                    a.forward_key.is_not(None),
                    a.status.in_(("processing", "ready")),
                )
            )
        ).one()
        if count >= 20 or total + item.content_size > 500 * 1024**2:
            raise AppError("forward_limit", 429)
        row = a(
            id=uuid4(),
            upload_id=uuid4(),
            owner_id=actor,
            chat_id=cmd.chat_id,
            membership_id=cmd.membership_id,
            status="pending",
            input_removed=True,
            name=item.name,
            kind=item.kind,
            size=item.size,
            mime=item.mime,
            digest=item.digest,
            content_type=item.content_type,
            content_size=item.content_size,
            has_preview=item.has_preview,
            width=item.width,
            height=item.height,
            duration=item.duration,
            waveform=item.waveform,
            created_at=now,
            available_at=now,
            forward_key=cmd.client_message_id,
            forward_digest=digest,
            copy_from=source,
        )
        self.session.add(row)
        await self.session.flush()
        # The transactional outbox is triggered on status UPDATE.
        row.status = "processing"
        await self.session.flush()
        return None

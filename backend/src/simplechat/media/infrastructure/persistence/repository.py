from datetime import datetime
from uuid import UUID

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from simplechat.media.domain import FileInfo, Purpose

from .models import AssetRow as Row


class SqlMediaStore:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def create(
        self,
        identifier: UUID,
        upload: UUID,
        actor: UUID,
        chat: UUID | None,
        mid: UUID | None,
        name: str,
        kind: Purpose,
        mime: str,
        size: int,
        now: datetime,
    ) -> None:
        self.session.add(
            Row(
                id=identifier,
                upload_id=upload,
                owner_id=actor,
                chat_id=chat,
                membership_id=mid,
                name=name,
                kind=kind,
                mime=mime,
                size=size,
                status="pending",
                created_at=now,
                available_at=now,
            )
        )

    async def lookup(
        self,
        *,
        upload: UUID | None = None,
        identifier: UUID | None = None,
        message: UUID | None = None,
        lock: bool = False,
    ) -> Row | None:
        assert upload or identifier or message
        where = (
            Row.upload_id == upload
            if upload
            else Row.id == identifier
            if identifier
            else Row.message_id == message
        )
        q = select(Row).where(where).execution_options(populate_existing=True)
        return (await self.session.execute(q.with_for_update() if lock else q)).scalar_one_or_none()

    async def avatar(
        self, chat: UUID | None, account: UUID | None, lock: bool = False
    ) -> Row | None:
        q = select(Row).where(Row.kind == "avatar", Row.status == "attached", Row.chat_id == chat)
        if chat is None:
            if lock:
                await self.session.execute(
                    text("select pg_advisory_xact_lock(hashtextextended(:account, 1))"),
                    {"account": str(account)},
                )
            q = q.where(Row.owner_id == account)
        return (await self.session.execute(q.with_for_update() if lock else q)).scalar_one_or_none()

    async def avatars(self, people: set[UUID], chats: set[UUID]) -> dict[UUID, UUID]:
        q = select(func.coalesce(Row.chat_id, Row.owner_id), Row.id).where(
            Row.kind == "avatar",
            Row.status == "attached",
            or_(Row.chat_id.in_(chats), and_(Row.chat_id.is_(None), Row.owner_id.in_(people))),
        )
        return {key: asset for key, asset in await self.session.execute(q)}

    async def files(self, ids: set[UUID]) -> dict[UUID, FileInfo]:
        q = select(Row).where(Row.id.in_(ids), Row.status == "attached")
        return {
            r.id: FileInfo(
                r.id,
                r.name,
                r.content_type or r.mime,
                r.content_size or r.size,
                r.has_preview,
                r.width,
                r.height,
                r.duration,
                True if r.kind == "voice" else None,
                r.waveform if r.kind == "voice" else None,
            )
            for r in await self.session.scalars(q)
        }

    async def flush(self) -> None:
        await self.session.flush()

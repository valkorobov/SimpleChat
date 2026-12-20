from dataclasses import dataclass
from uuid import UUID

from simplechat.conversations.application.ports.inbound import ChatAccess
from simplechat.shared.errors import AppError
from simplechat.sync.application.ports.inbound import ChangeJournal


@dataclass
class AccessAdapter:
    chats: ChatAccess
    journal: ChangeJournal

    async def check(
        self, actor: UUID, chat: UUID, mid: UUID | None, *, write: bool, avatar: bool = False
    ) -> None:
        access = await self.chats.authorize(actor, chat, mid, write=write)
        if avatar and (not access.group or (write and access.role == "member")):
            raise AppError("forbidden", 403)
        if write and access.blocked:
            raise AppError("blocked", 403)

    async def avatar_changed(self, actor: UUID, chat: UUID | None) -> None:
        if chat:
            await self.journal.append(chat, await self.chats.change(chat), "chat.updated", chat)
        else:
            viewers = await self.chats.avatar_viewers(actor)
            await self.journal.users_changed(viewers | {actor})

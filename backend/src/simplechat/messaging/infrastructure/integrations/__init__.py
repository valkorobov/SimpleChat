from dataclasses import dataclass
from uuid import UUID

from simplechat.conversations.application.ports.inbound import ChatAccess
from simplechat.identity.application.ports.inbound import ProfileLookup
from simplechat.media.application.ports.inbound import Assets
from simplechat.messaging.application.ports.inbound import Attachment, Author, ChatEvent
from simplechat.messaging.application.ports.outbound import ChatState, JournalWindow
from simplechat.messaging.domain import TextMessage
from simplechat.sync.application.ports.inbound import ChangeJournal


@dataclass(slots=True)
class AttachmentAdapter:
    media: Assets

    async def attach(
        self, asset: UUID, actor: UUID, chat: UUID, mid: UUID, kind: str, message: UUID
    ) -> None:
        await self.media.attach(asset, actor, chat, mid, kind, message)

    async def release(self, asset: UUID) -> None:
        await self.media.release(asset)

    async def files(self, ids: set[UUID]) -> dict[UUID, Attachment]:
        return {
            key: Attachment(
                key,
                f.name,
                f.mime,
                f.size,
                f.has_preview,
                f.width,
                f.height,
                f.duration,
                f.voice,
                f.waveform,
            )
            for key, f in (await self.media.files(ids)).items()
        }

    def active(self, sticker: str) -> bool:
        return self.media.active(sticker)


@dataclass(slots=True)
class ConversationAdapter:
    access: ChatAccess
    profiles: ProfileLookup

    async def roles(self, chat_id: UUID) -> dict[UUID, str]:
        return await self.access.roles(chat_id)

    async def change(self, chat_id: UUID) -> int:
        return await self.access.change(chat_id)

    async def authors(self, ids: set[UUID]) -> dict[UUID, Author]:
        return {
            key: Author(key, p.username, p.display_name)
            for key, p in (await self.profiles.profiles(ids)).items()
        }

    async def authorize(
        self, account_id: UUID, chat_id: UUID, membership_id: UUID | None, *, write: bool
    ) -> ChatState:
        access = await self.access.authorize(account_id, chat_id, membership_id, write=write)
        return ChatState(
            access.membership_id, access.last_event_seq, access.group, access.blocked, access.role
        )

    async def advance(self, chat_id: UUID) -> int:
        return await self.access.advance(chat_id)


@dataclass(slots=True)
class JournalAdapter:
    journal: ChangeJournal

    async def changed(self, message: TextMessage, kind: str) -> None:
        await self.journal.append(message.chat_id, message.updated_seq, kind, message.message_id)

    async def message_created(self, message: TextMessage) -> None:
        await self.journal.append(
            message.chat_id, message.created_seq, "message.created", message.message_id
        )

    async def page(self, chat_id: UUID, after: int, limit: int) -> JournalWindow:
        page = await self.journal.page(chat_id, after, limit)
        return JournalWindow(
            floor=page.floor,
            events=tuple(ChatEvent(e.seq, e.kind, e.entity_id) for e in page.events),
        )

from dataclasses import dataclass
from uuid import UUID

from simplechat.conversations.application.ports.inbound import LastMessage, Peer, SystemPreview
from simplechat.conversations.application.ports.outbound import ChatPreview
from simplechat.conversations.domain import ReadSpan
from simplechat.identity.application.ports.inbound import ProfileLookup
from simplechat.identity.application.ports.inbound.security import SecurityPreviewLookup
from simplechat.messaging.application.ports.inbound import PreviewLookup
from simplechat.sync.application.ports.inbound import ChangeJournal


@dataclass(slots=True)
class PersonalChangesAdapter:
    journal: ChangeJournal

    async def user_changed(self, account_id: UUID) -> None:
        await self.journal.user_changed(account_id)

    async def users_changed(self, account_ids: set[UUID]) -> None:
        await self.journal.users_changed(account_ids)


@dataclass(slots=True)
class SecurityPreviewAdapter:
    source: SecurityPreviewLookup

    async def preview(self, account_id: UUID) -> SystemPreview | None:
        event = await self.source.preview(account_id)
        if event is None:
            return None
        return SystemPreview(
            event.id, event.kind, event.created_at, event.count, event.unread_count
        )


@dataclass(slots=True)
class ProfileAdapter:
    source: ProfileLookup

    async def profiles(self, account_ids: set[UUID]) -> dict[UUID, Peer]:
        profiles = await self.source.profiles(account_ids)
        return {
            key: Peer(value.account_id, value.username, value.display_name)
            for key, value in profiles.items()
        }


@dataclass(slots=True)
class PreviewAdapter:
    source: PreviewLookup

    async def has_message(self, chat_id: UUID, created_seq: int) -> bool:
        return await self.source.has_message(chat_id, created_seq)

    async def receipt_spans(
        self, chat_id: UUID, reader: UUID, after: int, through: int
    ) -> dict[UUID, list[ReadSpan]]:
        spans = await self.source.receipt_spans(chat_id, reader, after, through)
        return {sender: [ReadSpan(*pair) for pair in ranges] for sender, ranges in spans.items()}

    async def previews(
        self, account_id: UUID, positions: dict[UUID, int], *, include_unread: bool = True
    ) -> dict[UUID, ChatPreview]:
        previews = await self.source.previews(account_id, positions, include_unread=include_unread)
        return {
            key: ChatPreview(
                LastMessage(
                    value.message_id,
                    value.sender_id,
                    value.text,
                    value.created_at,
                    value.created_seq,
                    deleted_at=value.deleted_at,
                ),
                value.unread_count,
            )
            for key, value in previews.items()
        }

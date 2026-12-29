from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from simplechat.conversations.application.ports.inbound import (
    Access,
    LastMessage,
    Peer,
    SnapshotEntry,
    SystemPreview,
)
from simplechat.conversations.domain import DirectEntry, DirectPair, ReadSpan


class ConversationRepository(Protocol):
    async def open_saved(
        self, actor: UUID, chat: UUID, membership: UUID, now: datetime, *, create: bool
    ) -> tuple[DirectEntry, bool]: ...

    async def open_direct(
        self,
        pair: DirectPair,
        actor_id: UUID,
        chat_id: UUID,
        first_membership_id: UUID,
        second_membership_id: UUID,
        now: datetime,
    ) -> DirectEntry: ...

    async def entries(self, account_id: UUID) -> list[DirectEntry]: ...

    async def snapshot_entries(self, account_id: UUID) -> list[SnapshotEntry]: ...

    async def access(self, account_id: UUID, chat_id: UUID, *, lock: bool) -> Access | None: ...

    async def reveal(self, chat_id: UUID) -> None: ...

    async def readers(self, chat_id: UUID) -> set[UUID]: ...
    async def typing_peer(
        self, account_id: UUID, chat_id: UUID, membership_id: UUID
    ) -> UUID | None: ...
    async def presence_peers(self, account_id: UUID) -> dict[UUID, UUID]: ...
    async def avatar_viewers(self, account_id: UUID) -> set[UUID]: ...
    async def roles(self, chat_id: UUID) -> dict[UUID, str]: ...

    async def advance(self, chat_id: UUID) -> int: ...

    async def read_through(self, membership_id: UUID, seq: int) -> tuple[int, bool]: ...

    async def record_receipts(
        self, chat_id: UUID, spans: dict[UUID, list[ReadSpan]]
    ) -> set[UUID]: ...


class PersonalChanges(Protocol):
    async def user_changed(self, account_id: UUID) -> None: ...
    async def users_changed(self, account_ids: set[UUID]) -> None: ...


class SystemPreviewReader(Protocol):
    async def preview(self, account_id: UUID) -> SystemPreview | None: ...


@dataclass(frozen=True, slots=True)
class ChatPreview:
    message: LastMessage
    unread_count: int


class Avatars(Protocol):
    async def avatars(self, people: set[UUID], chats: set[UUID]) -> dict[UUID, UUID]: ...


class ProfileReader(Protocol):
    async def profiles(self, account_ids: set[UUID]) -> dict[UUID, Peer]: ...


class PreviewReader(Protocol):
    async def has_message(self, chat_id: UUID, created_seq: int) -> bool: ...

    async def receipt_spans(
        self, chat_id: UUID, reader: UUID, after: int, through: int
    ) -> dict[UUID, list[ReadSpan]]: ...

    async def previews(
        self, account_id: UUID, positions: dict[UUID, int], *, include_unread: bool = True
    ) -> dict[UUID, ChatPreview]: ...

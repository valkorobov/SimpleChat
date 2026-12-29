from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from simplechat.messaging.application.ports.inbound import (
    Attachment,
    Author,
    ChatEvent,
    ForwardMessage,
    ForwardOrigin,
)
from simplechat.messaging.domain import Reaction, TextMessage


@dataclass(frozen=True, slots=True)
class ChatState:
    membership_id: UUID
    last_event_seq: int
    group: bool = False
    blocked: bool = False
    role: str = "member"


class Attachments(Protocol):
    async def attach(
        self, asset: UUID, actor: UUID, chat: UUID, mid: UUID, kind: str, message: UUID
    ) -> None: ...
    async def release(self, asset: UUID) -> None: ...
    async def files(self, ids: set[UUID]) -> dict[UUID, Attachment]: ...
    def active(self, sticker: str) -> bool: ...


class Conversations(Protocol):
    async def roles(self, chat_id: UUID) -> dict[UUID, str]: ...
    async def change(self, chat_id: UUID) -> int: ...

    async def authors(self, ids: set[UUID]) -> dict[UUID, Author]: ...

    async def authorize(
        self, account_id: UUID, chat_id: UUID, membership_id: UUID | None, *, write: bool
    ) -> ChatState: ...

    async def advance(self, chat_id: UUID) -> int: ...


@dataclass(frozen=True, slots=True)
class JournalWindow:
    floor: int
    events: tuple[ChatEvent, ...]


class Journal(Protocol):
    async def changed(self, message: TextMessage, kind: str) -> None: ...

    async def page(self, chat_id: UUID, after: int, limit: int) -> JournalWindow: ...

    async def message_created(self, message: TextMessage) -> None: ...


class SubmissionCollision(Exception):
    """A concurrent transaction won the unique sender/client ID constraint."""


@dataclass(frozen=True, slots=True)
class Submission:
    message: TextMessage
    digest: bytes


class MessageStore(Protocol):
    async def locate(self, identifier: UUID) -> UUID | None: ...
    async def reactions(self, actor: UUID, ids: set[UUID]) -> dict[UUID, tuple[Reaction, ...]]: ...
    async def react(self, actor: UUID, identifier: UUID, emoji: str, on: bool) -> bool: ...
    async def save(self, message: TextMessage, actor: UUID, mid: UUID) -> None: ...

    async def find(self, sender_id: UUID, client_message_id: UUID) -> Submission | None: ...

    async def add(self, submission: Submission) -> None: ...

    async def latest(self, chat_id: UUID, before: int | None, count: int) -> list[TextMessage]:
        """Return at most count messages, newest first, excluding the boundary."""
        ...

    async def following(self, chat_id: UUID, after: int, limit: int) -> list[TextMessage]:
        """Return at most limit messages, oldest first, excluding the boundary."""
        ...

    async def by_ids(self, chat_id: UUID, message_ids: set[UUID]) -> dict[UUID, TextMessage]:
        """Resolve only messages belonging to the authorized chat in the caller's snapshot."""
        ...


class Forwarding(Protocol):
    async def lock_chats(self, cmd: ForwardMessage) -> str | None: ...
    async def reserve(self, actor: UUID, key: UUID, digest: bytes) -> Submission | None: ...
    async def copy(
        self, cmd: ForwardMessage, source: UUID, digest: bytes, message: UUID
    ) -> UUID | None: ...
    async def origins(self, actor: UUID, chat: UUID, copies: set[UUID]) -> list[ForwardOrigin]: ...

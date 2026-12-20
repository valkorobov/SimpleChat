from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from simplechat.messaging.application.ports.inbound import Author, ChatEvent
from simplechat.messaging.domain import TextMessage


@dataclass(frozen=True, slots=True)
class ChatState:
    membership_id: UUID
    last_event_seq: int
    group: bool = False
    blocked: bool = False


class Conversations(Protocol):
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
    async def page(self, chat_id: UUID, after: int, limit: int) -> JournalWindow: ...

    async def message_created(self, message: TextMessage) -> None: ...


class SubmissionCollision(Exception):
    """A concurrent transaction won the unique sender/client ID constraint."""


@dataclass(frozen=True, slots=True)
class Submission:
    message: TextMessage
    digest: bytes


class MessageStore(Protocol):
    async def find(self, sender_id: UUID, client_message_id: UUID) -> Submission | None: ...

    async def add(self, submission: Submission) -> None: ...

    async def latest(self, chat_id: UUID, before: int | None, count: int) -> list[TextMessage]:
        """Return at most count messages, newest first, excluding the boundary."""
        ...

    async def by_ids(self, chat_id: UUID, message_ids: set[UUID]) -> dict[UUID, TextMessage]:
        """Resolve only messages belonging to the authorized chat in the caller's snapshot."""
        ...

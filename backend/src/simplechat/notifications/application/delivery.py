"""Public alert contents and retry policy. No message text or device information."""

import random
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol
from uuid import UUID

MAX_ATTEMPTS = 5


@dataclass(frozen=True, slots=True)
class Outcome:
    error: str | None = None
    retry: bool = False
    invalid: bool = False
    minimum_delay: int = 0

    def next_delay(self, attempt: int) -> timedelta | None:
        if not self.retry or attempt >= MAX_ATTEMPTS:
            return None
        delay = self.minimum_delay + 10 * 2 ** (attempt - 1)
        return timedelta(seconds=delay + random.uniform(0, delay * 0.1))


class Sender(Protocol):
    async def send(self, job_id: UUID, token: str, payload: dict[str, object]) -> Outcome: ...


class PushAccess(Protocol):
    async def allowed(
        self,
        account_id: UUID,
        session_id: UUID,
        *,
        generation: int | None = None,
        event_id: int | None = None,
    ) -> bool: ...

    async def message_chat(
        self, account_id: UUID, message_id: UUID, membership_id: UUID
    ) -> UUID | None: ...


def alert(
    chat_id: UUID | None, membership_id: UUID | None, event_id: int | None
) -> dict[str, object]:
    if event_id is not None:
        return {
            "aps": {"alert": {"body": "Событие безопасности"}, "sound": "default"},
            "kind": "security",
            "event_id": event_id,
        }
    if chat_id is None or membership_id is None:
        raise ValueError("Missing chat destination")
    return {
        "aps": {"alert": {"body": "Новое сообщение"}, "sound": "default"},
        "kind": "message",
        "chat_id": str(chat_id),
        "membership_id": str(membership_id),
    }

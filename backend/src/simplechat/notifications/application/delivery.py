"""Access to current notification content and neutral APNs routing hints."""

import random
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol
from uuid import UUID

from simplechat.notifications.application.content import (
    MembershipContent,
    MessageContent,
    SecurityContent,
)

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


@dataclass(frozen=True, slots=True)
class MessageAlert:
    chat_id: UUID
    content: MessageContent | None


@dataclass(frozen=True, slots=True)
class MembershipAlert:
    chat_id: UUID
    content: MembershipContent | None


@dataclass(frozen=True, slots=True)
class SecurityAlert:
    login: bool
    content: SecurityContent | None


type Alert = MessageAlert | MembershipAlert | SecurityAlert


class PushAccess(Protocol):
    async def allowed(
        self, account_id: UUID, session_id: UUID, *, generation: int | None = None
    ) -> bool: ...

    async def message(
        self, account_id: UUID, message_id: UUID, membership_id: UUID, *, detailed: bool
    ) -> MessageAlert | None: ...

    async def membership(
        self, account_id: UUID, membership_id: UUID, seq: int, *, detailed: bool
    ) -> MembershipAlert | None: ...

    async def security(
        self, account_id: UUID, session_id: UUID, event_id: int, *, detailed: bool
    ) -> SecurityAlert | None: ...


def neutral_payload(
    alert: Alert, membership_id: UUID | None, event_id: int | None
) -> dict[str, object]:
    """Only these fields may be shown without decrypting a device-specific preview."""
    if isinstance(alert, SecurityAlert):
        if event_id is None:
            raise ValueError("Missing security destination")
        body = "Новый вход в SimpleChat" if alert.login else "Событие безопасности"
        return {
            "aps": {"alert": {"body": body}, "sound": "default"},
            "kind": "security",
            "event_id": event_id,
        }
    if membership_id is None:
        raise ValueError("Missing chat destination")
    change = isinstance(alert, MembershipAlert)
    body = "Состав группы изменился" if change else "Новое сообщение"
    return {
        "aps": {"alert": {"body": body}, "sound": "default"},
        "kind": "membership" if change else "message",
        "chat_id": str(alert.chat_id),
        "membership_id": str(membership_id),
    }

"""Access to current notification content and per-channel routing hints."""

import random
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal, Protocol, runtime_checkable
from uuid import UUID

from simplechat.notifications.application.content import (
    MembershipContent,
    MessageContent,
    SecurityContent,
    display_fields,
)
from simplechat.notifications.application.web import WebPolicy, WebSubscription

MAX_ATTEMPTS = 5
type Client = Literal["ios", "web"]
type Channel = Literal["apns", "web"]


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

    async def close(self) -> None: ...


@runtime_checkable
class WebSender(Protocol):
    @property
    def policy(self) -> WebPolicy: ...

    async def send(
        self, subscription: WebSubscription, key_id: str, payload: dict[str, object], ttl: int
    ) -> Outcome: ...

    async def close(self) -> None: ...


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
        self,
        account_id: UUID,
        session_id: UUID,
        *,
        generation: int | None = None,
        client: Client = "ios",
    ) -> bool: ...

    async def message(
        self, account_id: UUID, message_id: UUID, membership_id: UUID, *, detailed: bool
    ) -> MessageAlert | None: ...

    async def membership(
        self, account_id: UUID, membership_id: UUID, seq: int, *, detailed: bool
    ) -> MembershipAlert | None: ...

    async def security(
        self,
        account_id: UUID,
        session_id: UUID,
        event_id: int,
        *,
        detailed: bool,
        client: Client = "ios",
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


def web_payload(
    alert: Alert,
    membership_id: UUID | None,
    event_id: int | None,
    *,
    job_id: UUID,
    binding_id: UUID,
    revision: str,
    detailed: bool,
) -> dict[str, object]:
    """The service worker accepts only typed destinations, never a URL or command."""
    data: dict[str, object] = {
        "v": 1,
        "job_id": str(job_id),
        "binding_id": str(binding_id),
        "revision": revision,
    }
    if isinstance(alert, SecurityAlert):
        if event_id is None or not 0 < event_id < 2**53:
            raise ValueError("Invalid security destination")
        data.update(kind="security", event_id=event_id, login=alert.login)
    else:
        if membership_id is None:
            raise ValueError("Missing chat destination")
        data.update(
            kind="membership" if isinstance(alert, MembershipAlert) else "message",
            chat_id=str(alert.chat_id),
            membership_id=str(membership_id),
        )
    if detailed and alert.content is not None:
        data.update(display_fields(alert.content))
    return data

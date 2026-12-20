from dataclasses import dataclass
from uuid import UUID

from simplechat.messaging.application.ports.inbound import (
    MAX_EVENT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    Author,
    EventPage,
    HistoryPage,
    MessageView,
    SendMessage,
    SendResult,
)
from simplechat.messaging.application.ports.outbound import (
    Conversations,
    Journal,
    MessageStore,
    Submission,
    SubmissionCollision,
)
from simplechat.messaging.domain import (
    InvalidText,
    TextMessage,
    normalize_text,
    submission_digest,
)
from simplechat.shared.errors import AppError
from simplechat.shared.ports import Clock, Ids, UnitOfWork

MAX_SEQUENCE = 2**63 - 1


def _view(message: TextMessage, account_id: UUID, author: Author | None = None) -> MessageView:
    return MessageView(
        message_id=message.message_id,
        author=author,
        chat_id=message.chat_id,
        sender_id=message.sender_id,
        client_message_id=(message.client_message_id if message.sender_id == account_id else None),
        text=message.text,
        created_seq=message.created_seq,
        updated_seq=message.updated_seq,
        content_version=message.content_version,
        created_at=message.created_at,
    )


@dataclass(slots=True)
class MessagingService:
    uow: UnitOfWork
    chats: Conversations
    messages: MessageStore
    journal: Journal
    clock: Clock
    ids: Ids

    async def send(self, command: SendMessage) -> SendResult:
        try:
            text = normalize_text(command.text)
        except InvalidText as exc:
            raise AppError("invalid_message_text", 422) from exc
        digest = submission_digest(command.chat_id, text)
        try:
            async with self.uow.transaction(snapshot=False):
                result, group = await self._find_authorized(command, digest)
                if result is not None:
                    return result
                seq = await self.chats.advance(command.chat_id)
                message = TextMessage(
                    message_id=self.ids.new(),
                    chat_id=command.chat_id,
                    sender_id=command.account_id,
                    client_message_id=command.client_message_id,
                    text=text,
                    created_seq=seq,
                    updated_seq=seq,
                    content_version=1,
                    created_at=self.clock.now(),
                )
                await self.messages.add(Submission(message, digest))
                await self.journal.message_created(message)
                author = (
                    (await self.chats.authors({command.account_id})).get(command.account_id)
                    if group
                    else None
                )
                return SendResult(_view(message, command.account_id, author), created=True)
        except SubmissionCollision:
            # A different chat can use the same client UUID while we hold our chat lock.
            # Roll back the sequence increment before checking the winning submission.
            async with self.uow.transaction(snapshot=False):
                result, group = await self._find_authorized(command, digest)
                if result is None:
                    raise AppError("idempotency_conflict", 409) from None
                return result

    async def _find_authorized(
        self, command: SendMessage, digest: bytes
    ) -> tuple[SendResult | None, bool]:
        access = await self.chats.authorize(
            command.account_id, command.chat_id, command.membership_id, write=True
        )
        if access.blocked:
            raise AppError("blocked", 403)
        previous = await self.messages.find(command.account_id, command.client_message_id)
        if previous is None:
            return None, access.group
        if previous.message.chat_id != command.chat_id or previous.digest != digest:
            raise AppError("idempotency_conflict", 409)
        author = (
            (await self.chats.authors({command.account_id})).get(command.account_id)
            if access.group
            else None
        )
        return SendResult(
            _view(previous.message, command.account_id, author), created=False
        ), access.group

    async def history(
        self, account_id: UUID, chat_id: UUID, *, before: int | None = None, limit: int = 50
    ) -> HistoryPage:
        if not 1 <= limit <= MAX_PAGE_SIZE:
            raise AppError("invalid_limit", 422)
        if before is not None and not 1 <= before <= MAX_SEQUENCE:
            raise AppError("invalid_cursor", 422)
        async with self.uow.transaction(snapshot=True):
            access = await self.chats.authorize(account_id, chat_id, None, write=False)
            rows = await self.messages.latest(chat_id, before, limit + 1)
            authors = await self.chats.authors({r.sender_id for r in rows}) if access.group else {}
            return HistoryPage(
                membership_id=access.membership_id,
                snapshot_seq=access.last_event_seq,
                items=tuple(
                    _view(row, account_id, authors.get(row.sender_id))
                    for row in reversed(rows[:limit])
                ),
                has_more=len(rows) > limit,
            )

    async def events(
        self, account_id: UUID, chat_id: UUID, *, after: int, limit: int = 100
    ) -> EventPage:
        if not 0 <= after <= MAX_SEQUENCE:
            raise AppError("invalid_cursor", 422)
        if not 1 <= limit <= MAX_EVENT_PAGE_SIZE:
            raise AppError("invalid_limit", 422)

        async with self.uow.transaction(snapshot=True):
            access = await self.chats.authorize(account_id, chat_id, None, write=False)
            last = access.last_event_seq
            if after > last:
                raise AppError("cursor_expired", 410)

            page = await self.journal.page(chat_id, after, limit)
            # last is from the same snapshot. A short page before last is itself a gap.
            if (
                after < page.floor
                or len(page.events) != min(limit, last - after)
                or any(e.seq != seq for seq, e in enumerate(page.events, start=after + 1))
            ):
                raise AppError("cursor_expired", 410)

            # Forward unknown event kinds for client-side snapshot recovery. Never
            # interpret their entity IDs as message references.
            ids = dict.fromkeys(e.entity_id for e in page.events if e.kind == "message.created")
            rows = await self.messages.by_ids(chat_id, set(ids)) if ids else {}
            authors = (
                await self.chats.authors({r.sender_id for r in rows.values()})
                if access.group
                else {}
            )
            messages = []
            for message_id in ids:
                row = rows.get(message_id)
                if row is None or row.chat_id != chat_id or row.message_id != message_id:
                    raise AppError("cursor_expired", 410)
                messages.append(_view(row, account_id, authors.get(row.sender_id)))

            next_after = after + len(page.events)
            return EventPage(
                membership_id=access.membership_id,
                events=page.events,
                messages=tuple(messages),
                next_after=next_after,
                last_event_seq=last,
                has_more=next_after < last,
            )

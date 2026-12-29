import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from hashlib import sha256
from uuid import UUID

from simplechat.messaging.application.ports.inbound import (
    MAX_EVENT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    PREVIEW_LENGTH,
    Author,
    DeletedReplyTarget,
    EventPage,
    ForwardAuthor,
    ForwardMessage,
    ForwardOrigin,
    HistoryPage,
    MessageContext,
    MessageView,
    ReplyPreview,
    SendMessage,
    SendResult,
    VersionConflict,
)
from simplechat.messaging.application.ports.outbound import (
    Attachments,
    ChatState,
    Conversations,
    Forwarding,
    Journal,
    MessageStore,
    Submission,
    SubmissionCollision,
)
from simplechat.messaging.domain import (
    EMOJIS,
    MESSAGE_EVENTS,
    InvalidText,
    Mention,
    TextMessage,
    caption,
    media_digest,
    normalize_text,
    reply_digest,
    submission_digest,
    validate_mentions,
)
from simplechat.shared.errors import AppError
from simplechat.shared.ports import Clock, Ids, UnitOfWork

MAX_SEQUENCE = 2**63 - 1
CONTEXT_RADIUS = 20


def _reply_preview(
    target: TextMessage, authors: dict[UUID, Author]
) -> ReplyPreview | DeletedReplyTarget:
    if target.deleted_at is not None:
        return DeletedReplyTarget(
            target.message_id, target.created_seq, target.updated_seq, target.deleted_at
        )
    return ReplyPreview(
        message_id=target.message_id,
        created_seq=target.created_seq,
        updated_seq=target.updated_seq,
        sender_id=target.sender_id,
        kind=target.kind,
        text="Голосовое сообщение" if target.kind == "voice" else target.text[:PREVIEW_LENGTH],
        author=authors.get(target.sender_id),
    )


def _may_delete(actor: UUID, access: ChatState, sender: UUID, roles: dict[UUID, str]) -> bool:
    if actor == sender:
        return True
    if not access.group:
        return False
    return access.role == "owner" or (
        access.role == "admin" and roles.get(sender, "member") == "member"
    )


@dataclass(slots=True)
class MessagingService:
    uow: UnitOfWork
    chats: Conversations
    messages: MessageStore
    journal: Journal
    clock: Clock
    ids: Ids
    assets: Attachments | None = None
    prepare_mentions: Callable[[set[UUID]], Awaitable[None]] | None = None
    forwarding: Forwarding | None = None

    async def _views(
        self,
        actor: UUID,
        access: ChatState,
        rows: list[TextMessage],
        *,
        target: TextMessage | None = None,
    ) -> tuple[MessageView, ...]:
        if not rows:
            return ()
        # Resolve one level only. Reuse rows from this page or the validated send
        # target, and keep extra rows out of event pages and attachment lookups.
        reply_ids = {
            row.reply_to_message_id
            for row in rows
            if row.reply_to_message_id is not None and not row.deleted_at
        }
        sources = {row.message_id: row for row in rows}
        if target is not None:
            sources[target.message_id] = target
        if missing := reply_ids - sources.keys():
            sources.update(await self.messages.by_ids(rows[0].chat_id, missing))
        authors = (
            await self.chats.authors(
                {row.sender_id for row in sources.values() if not row.deleted_at}
            )
            if access.group
            else {}
        )
        previews = {
            source.message_id: _reply_preview(source, authors)
            for source in sources.values()
            if source.message_id in reply_ids and source.chat_id == rows[0].chat_id
        }
        roles = (
            await self.chats.roles(rows[0].chat_id)
            if access.group and access.role == "admin"
            else {}
        )
        changed = {
            row.message_id
            for row in rows
            if row.updated_seq > row.created_seq and not row.deleted_at
        }
        reactions = await self.messages.reactions(actor, changed) if changed else {}
        ids = {row.asset_id for row in rows if row.asset_id is not None}
        files = await self.assets.files(ids) if ids and self.assets else {}
        return tuple(
            MessageView(
                message_id=row.message_id,
                chat_id=row.chat_id,
                sender_id=row.sender_id,
                client_message_id=row.client_message_id if actor == row.sender_id else None,
                created_seq=row.created_seq,
                updated_seq=row.updated_seq,
                content_version=row.content_version,
                created_at=row.created_at,
                text=row.text,
                kind=row.kind,
                attachment=files.get(row.asset_id) if row.asset_id else None,
                sticker_id=row.sticker_id,
                reply_to=previews.get(row.reply_to_message_id)
                if row.reply_to_message_id and not row.deleted_at
                else None,
                mentions=row.mentions,
                author=authors.get(row.sender_id) if not row.deleted_at else None,
                edited_at=row.edited_at,
                deleted_at=row.deleted_at,
                reactions=reactions.get(row.message_id, ()),
                forwarded_from=ForwardAuthor(row.forward_author)
                if row.forward_author and not row.deleted_at
                else None,
                can_edit=not row.forward_author
                and actor == row.sender_id
                and not access.blocked
                and row.deleted_at is None
                and row.kind not in ("sticker", "voice"),
                can_delete=row.deleted_at is None
                and _may_delete(actor, access, row.sender_id, roles),
            )
            for row in rows
        )

    async def _participants(
        self, access: ChatState, chat_id: UUID, mentions: tuple[Mention, ...]
    ) -> set[UUID]:
        if not access.group:
            raise AppError("invalid_mentions", 422)
        members = await self.chats.roles(chat_id)
        return {m.account_id for m in mentions if m.account_id in members}

    async def _mentions(
        self,
        access: ChatState,
        chat_id: UUID,
        text: str,
        mentions: tuple[Mention, ...],
        old: TextMessage | None = None,
    ) -> None:
        if not mentions:
            return
        authors = await self.chats.authors(await self._participants(access, chat_id, mentions))
        try:
            validate_mentions(
                text,
                mentions,
                {key: p.username for key, p in authors.items()},
                prior_text=old.text if old else "",
                prior=old.mentions if old else (),
            )
        except InvalidText as e:
            raise AppError("invalid_mentions", 422) from e

    async def _target(
        self, actor: UUID, mid: UUID, identifier: UUID
    ) -> tuple[ChatState, TextMessage]:
        chat = await self.messages.locate(identifier)
        if chat is None:
            raise AppError("message_not_found", 404)
        access = await self.chats.authorize(actor, chat, mid, write=True)
        return access, await self._in_chat(chat, identifier)

    async def _in_chat(self, chat: UUID, identifier: UUID) -> TextMessage:
        row = (await self.messages.by_ids(chat, {identifier})).get(identifier)
        if not row or row.chat_id != chat or row.message_id != identifier:
            raise AppError("message_not_found", 404)
        return row

    async def _save(
        self, actor: UUID, access: ChatState, row: TextMessage, event: str
    ) -> MessageView:
        row = replace(row, updated_seq=await self.chats.change(row.chat_id))
        await self.messages.save(row, actor, access.membership_id)
        await self.journal.changed(row, event)
        return (await self._views(actor, access, [row]))[0]

    async def edit(
        self,
        actor: UUID,
        mid: UUID,
        identifier: UUID,
        version: int,
        text: str,
        mentions: tuple[Mention, ...],
        is_caption: bool = False,
    ) -> MessageView:
        if mentions and self.prepare_mentions:
            async with self.uow.transaction():
                access, row = await self._target(actor, mid, identifier)
                if row.sender_id != actor:
                    raise AppError("forbidden", 403)
                ids = await self._participants(access, row.chat_id, mentions)
            if ids:
                await self.prepare_mentions(ids)
        async with self.uow.transaction():
            access, row = await self._target(actor, mid, identifier)
            if row.sender_id != actor:
                raise AppError("forbidden", 403)
            if access.blocked:
                raise AppError("blocked", 403)
            if row.deleted_at:
                raise AppError("message_deleted", 409)
            if (
                row.forward_author is not None
                or row.kind in ("sticker", "voice")
                or is_caption != (row.kind != "text")
                or (is_caption and mentions)
            ):
                raise AppError("invalid_edit", 422)
            if version != row.content_version:
                raise VersionConflict((await self._views(actor, access, [row]))[0])
            try:
                text = caption(text) if is_caption else normalize_text(text)
            except InvalidText as e:
                raise AppError("invalid_message_text", 422) from e
            await self._mentions(access, row.chat_id, text, mentions, row)
            if (text, mentions) == (row.text, row.mentions):
                return (await self._views(actor, access, [row]))[0]
            updated = replace(
                row,
                text=text,
                mentions=mentions,
                edited_at=self.clock.now(),
                content_version=row.content_version + 1,
            )
            return await self._save(actor, access, updated, "message.edited")

    async def delete(self, actor: UUID, mid: UUID, identifier: UUID) -> MessageView:
        async with self.uow.transaction():
            access, row = await self._target(actor, mid, identifier)
            roles = await self.chats.roles(row.chat_id) if access.group else {}
            if not _may_delete(actor, access, row.sender_id, roles):
                raise AppError("forbidden", 403)
            if row.deleted_at:
                return (await self._views(actor, access, [row]))[0]
            if row.asset_id and self.assets:
                await self.assets.release(row.asset_id)
            marker = replace(
                row,
                asset_id=None,
                forward_author=None,
                origin_chat=None,
                origin_message=None,
                origin_title=None,
                sticker_id=None,
                reply_to_message_id=None,
                text="",
                mentions=(),
                edited_at=None,
                deleted_at=self.clock.now(),
                content_version=row.content_version + 1,
            )
            return await self._save(actor, access, marker, "message.deleted")

    async def react(
        self, actor: UUID, mid: UUID, identifier: UUID, emoji: str, on: bool
    ) -> MessageView:
        if emoji not in EMOJIS:
            raise AppError("invalid_emoji", 422)
        async with self.uow.transaction():
            access, row = await self._target(actor, mid, identifier)
            if access.blocked and on:
                raise AppError("blocked", 403)
            if row.deleted_at:
                raise AppError("message_deleted", 409)
            if not await self.messages.react(actor, identifier, emoji, on):
                return (await self._views(actor, access, [row]))[0]
            return await self._save(actor, access, row, "reaction.changed")

    async def origins(
        self, actor: UUID, chat: UUID, mid: UUID, copies: set[UUID]
    ) -> list[ForwardOrigin]:
        if not self.forwarding:
            return []
        async with self.uow.transaction(snapshot=True):
            await self.chats.authorize(actor, chat, mid, write=False)
            return await self.forwarding.origins(actor, chat, copies)

    async def forward(self, cmd: ForwardMessage) -> SendResult | None:
        store = self.forwarding
        if not store or cmd.source_chat_id == cmd.chat_id:
            raise AppError("invalid_forward", 422)
        digest = sha256(
            b"forward-v1"
            + cmd.chat_id.bytes
            + cmd.membership_id.bytes
            + cmd.source_chat_id.bytes
            + cmd.source_membership_id.bytes
            + cmd.source_message_id.bytes
            + str(cmd.source_content_version).encode()
        ).digest()
        # A committed receipt depends only on current destination access. Finish
        # this transaction before taking any source locks for a new publication.
        async with self.uow.transaction(snapshot=False):
            if await self.messages.find(cmd.account_id, cmd.client_message_id):
                receipt, _ = await self._find_authorized(cmd, digest)
                if receipt:
                    return receipt

        async with self.uow.transaction(snapshot=False):
            title = await store.lock_chats(cmd)
            result, access = await self._find_authorized(cmd, digest)
            if result:
                return result
            if os.getenv("SIMPLECHAT_FORWARDING") != "1":
                raise AppError("forward_disabled", 403)
            try:
                source = await self.chats.authorize(
                    cmd.account_id, cmd.source_chat_id, cmd.source_membership_id, write=False
                )
            except AppError as error:
                raise AppError("message_not_found", 404) from error
            row = await self._in_chat(cmd.source_chat_id, cmd.source_message_id)
            if source.blocked or row.deleted_at or source.membership_id != cmd.source_membership_id:
                raise AppError("message_not_found", 404)
            if row.content_version != cmd.source_content_version:
                raise AppError("forward_source_changed", 409)
            author = row.forward_author
            group, original, name = row.origin_chat, row.origin_message, row.origin_title
            if not author:
                profile = (await self.chats.authors({row.sender_id})).get(row.sender_id)
                if not profile:
                    raise AppError("service_unavailable", 503)
                author = profile.display_name
                if source.group:
                    group, original, name = row.chat_id, row.message_id, title
            if row.sticker_id and (not self.assets or not self.assets.active(row.sticker_id)):
                raise AppError("sticker_not_found", 404)
            identifier = self.ids.new()
            asset = None
            if row.asset_id:
                asset = await store.copy(cmd, row.asset_id, digest, identifier)
                if not asset:
                    return None
            seq = await self.chats.advance(cmd.chat_id)
            message = TextMessage(
                message_id=identifier,
                chat_id=cmd.chat_id,
                sender_id=cmd.account_id,
                client_message_id=cmd.client_message_id,
                kind=row.kind,
                text=row.text,
                asset_id=asset,
                sticker_id=row.sticker_id,
                forward_author=author,
                origin_chat=group,
                origin_message=original,
                origin_title=name,
                created_seq=seq,
                updated_seq=seq,
                content_version=1,
                created_at=self.clock.now(),
            )
            await self.messages.add(Submission(message, digest))
            await self.journal.message_created(message)
            return SendResult(
                (await self._views(cmd.account_id, access, [message]))[0], created=True
            )

    async def send(self, command: SendMessage) -> SendResult:
        if command.kind == "voice" and (command.text or command.mentions or command.sticker_id):
            raise AppError("invalid_message_text", 422)
        try:
            text = normalize_text(command.text) if command.kind == "text" else caption(command.text)
        except InvalidText as exc:
            raise AppError("invalid_message_text", 422) from exc
        try:
            digest = (
                submission_digest(command.chat_id, text, command.mentions)
                if command.kind == "text"
                else media_digest(
                    command.chat_id, command.kind, command.asset_id, command.sticker_id, text
                )
            )
        except InvalidText as e:
            raise AppError("invalid_mentions", 422) from e
        if command.reply_to_message_id is not None:
            digest = reply_digest(digest, command.reply_to_message_id)
        if command.mentions and self.prepare_mentions:
            # Replays work during a directory outage. Never wait for Identity
            # with a chat lock held. Recheck access and membership on write.
            async with self.uow.transaction(snapshot=False):
                result, access = await self._find_authorized(command, digest)
                if result is not None:
                    return result
                ids = await self._participants(access, command.chat_id, command.mentions)
            if ids:
                await self.prepare_mentions(ids)
        try:
            async with self.uow.transaction(snapshot=False):
                result, access = await self._find_authorized(command, digest)
                if result is not None:
                    return result
                # An accepted reply remains replayable even if its target was deleted.
                target = None
                if command.reply_to_message_id is not None:
                    target = await self._in_chat(command.chat_id, command.reply_to_message_id)
                    if target.deleted_at is not None:
                        raise AppError("reply_target_deleted", 409)
                await self._mentions(access, command.chat_id, text, command.mentions)
                identifier = self.ids.new()
                if command.kind == "sticker":
                    if (
                        not self.assets
                        or not command.sticker_id
                        or not self.assets.active(command.sticker_id)
                    ):
                        raise AppError("sticker_not_found", 404)
                elif command.kind != "text":
                    if not self.assets or not command.asset_id:
                        raise AppError("asset_not_found", 404)
                    await self.assets.attach(
                        command.asset_id,
                        command.account_id,
                        command.chat_id,
                        command.membership_id,
                        command.kind,
                        identifier,
                    )
                seq = await self.chats.advance(command.chat_id)
                message = TextMessage(
                    message_id=identifier,
                    kind=command.kind,
                    asset_id=command.asset_id,
                    sticker_id=command.sticker_id,
                    reply_to_message_id=command.reply_to_message_id,
                    chat_id=command.chat_id,
                    sender_id=command.account_id,
                    client_message_id=command.client_message_id,
                    text=text,
                    mentions=command.mentions,
                    created_seq=seq,
                    updated_seq=seq,
                    content_version=1,
                    created_at=self.clock.now(),
                )
                await self.messages.add(Submission(message, digest))
                await self.journal.message_created(message)
                views = await self._views(command.account_id, access, [message], target=target)
                return SendResult(views[0], created=True)
        except SubmissionCollision:
            # A different chat can use the same client UUID while we hold our chat lock.
            # Roll back the sequence increment before checking the winning submission.
            async with self.uow.transaction(snapshot=False):
                result, access = await self._find_authorized(command, digest)
                if result is None:
                    raise AppError("idempotency_conflict", 409) from None
                return result

    async def _find_authorized(
        self, command: SendMessage | ForwardMessage, digest: bytes
    ) -> tuple[SendResult | None, ChatState]:
        access = await self.chats.authorize(
            command.account_id, command.chat_id, command.membership_id, write=True
        )
        if access.blocked:
            raise AppError("blocked", 403)
        if self.forwarding:
            previous = await self.forwarding.reserve(
                command.account_id, command.client_message_id, digest
            )
        else:
            previous = await self.messages.find(command.account_id, command.client_message_id)
        if previous is None:
            return None, access
        if previous.message.chat_id != command.chat_id or previous.digest != digest:
            raise AppError("idempotency_conflict", 409)
        return SendResult(
            (await self._views(command.account_id, access, [previous.message]))[0], created=False
        ), access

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
            return HistoryPage(
                membership_id=access.membership_id,
                snapshot_seq=access.last_event_seq,
                items=await self._views(account_id, access, list(reversed(rows[:limit]))),
                has_more=len(rows) > limit,
            )

    async def context(self, account_id: UUID, chat_id: UUID, message_id: UUID) -> MessageContext:
        async with self.uow.transaction(snapshot=True):
            access = await self.chats.authorize(account_id, chat_id, None, write=False)
            center = await self._in_chat(chat_id, message_id)
            # Sequence numbers also include edits, reactions and membership changes.
            # Find neighbors by row count, with one extra row to detect each boundary.
            size = CONTEXT_RADIUS
            before = await self.messages.latest(chat_id, center.created_seq, size + 1)
            after = await self.messages.following(chat_id, center.created_seq, size + 1)
            rows = [*reversed(before[:size]), center, *after[:size]]
            return MessageContext(
                membership_id=access.membership_id,
                snapshot_seq=access.last_event_seq,
                items=await self._views(account_id, access, rows),
                has_before=len(before) > size,
                has_after=len(after) > size,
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
            ids = dict.fromkeys(e.entity_id for e in page.events if e.kind in MESSAGE_EVENTS)
            rows = await self.messages.by_ids(chat_id, set(ids)) if ids else {}
            messages = []
            for message_id in ids:
                row = rows.get(message_id)
                if row is None or row.chat_id != chat_id or row.message_id != message_id:
                    raise AppError("cursor_expired", 410)
                messages.append(row)

            next_after = after + len(page.events)
            return EventPage(
                membership_id=access.membership_id,
                events=page.events,
                messages=await self._views(account_id, access, messages),
                next_after=next_after,
                last_event_seq=last,
                has_more=next_after < last,
            )

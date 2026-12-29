import os
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
from uuid import UUID

from simplechat.conversations.application.ports.inbound import (
    Access,
    ChatItem,
    ChatList,
    ChatSnapshot,
    ChatSnapshotV2,
    Peer,
    ReadState,
    SnapshotEntry,
    SnapshotRow,
    chat_item,
)
from simplechat.conversations.application.ports.outbound import (
    Avatars,
    ChatPreview,
    ConversationRepository,
    PersonalChanges,
    PreviewReader,
    ProfileReader,
    SystemPreviewReader,
)
from simplechat.conversations.domain import DirectEntry, DirectPair
from simplechat.shared.errors import AppError
from simplechat.shared.ports import Clock, Ids, UnitOfWork


@dataclass(slots=True)
class _SnapshotFields:
    avatars: dict[UUID, UUID]
    peers: dict[UUID, Peer]
    previews: dict[UUID, ChatPreview]
    reuse_counts: set[UUID]
    reuse_previews: set[UUID]

    def current(self, entry: DirectEntry | SnapshotEntry) -> tuple[Peer | None, ChatPreview | None]:
        peer = self.peers.get(entry.peer_id) if entry.peer_id else None
        if entry.peer_id and peer is None:
            # A partial response would look like revoked access to the client.
            raise AppError("profile_unavailable", 503)
        preview = self.previews.get(entry.chat_id)
        if preview and not peer and not entry.saved:
            preview = replace(
                preview,
                message=replace(preview.message, author=self.peers.get(preview.message.sender_id)),
            )
        return peer, preview


@dataclass(slots=True)
class ConversationService:
    uow: UnitOfWork
    repository: ConversationRepository
    profiles: ProfileReader
    previews: PreviewReader
    changes: PersonalChanges
    clock: Clock
    ids: Ids
    system: SystemPreviewReader | None = None
    media: Avatars | None = None
    prepare_profiles: Callable[[set[UUID]], Awaitable[None]] | None = None
    inbox_stage: Callable[[str], AbstractContextManager[object]] = nullcontext

    async def open_saved(self, account_id: UUID) -> tuple[ChatItem, bool]:
        async with self.uow.transaction(snapshot=False):
            entry, created = await self.repository.open_saved(
                account_id,
                self.ids.new(),
                self.ids.new(),
                self.clock.now(),
                create=os.getenv("SIMPLECHAT_SAVED_MESSAGES") == "1",
            )
            previews = await self.previews.previews(
                account_id, {entry.chat_id: entry.last_read_seq}
            )
            if created:
                await self.changes.user_changed(account_id)
            return _item(entry, None, previews.get(entry.chat_id)), created

    async def open_direct(self, account_id: UUID, peer_id: UUID) -> ChatItem:
        if self.prepare_profiles:
            await self.prepare_profiles({account_id, peer_id})
        if account_id == peer_id:
            raise AppError("self_chat", 422)
        pair = DirectPair.between(account_id, peer_id)
        async with self.uow.transaction(snapshot=False):
            peer = (await self.profiles.profiles({peer_id})).get(peer_id)
            if peer is None:
                raise AppError("peer_not_found", 404)
            entry = await self.repository.open_direct(
                pair,
                account_id,
                self.ids.new(),
                self.ids.new(),
                self.ids.new(),
                self.clock.now(),
            )
            previews = await self.previews.previews(
                account_id, {entry.chat_id: entry.last_read_seq}
            )
            await self.changes.user_changed(account_id)
            item = _item(entry, peer, previews.get(entry.chat_id))
            if self.media:
                return replace(
                    item, avatar_id=(await self.media.avatars({peer_id}, set())).get(peer_id)
                )
            return item

    async def list_chats(self, account_id: UUID) -> list[ChatItem]:
        return (await self.chat_list(account_id)).items

    async def chat_list(self, account_id: UUID) -> ChatList:
        system = await self.system.preview(account_id) if self.system else None
        snapshot = await self.snapshot(account_id, {})
        snapshot.items.sort(key=lambda item: item.sort_key, reverse=True)
        return ChatList(snapshot.items, system, snapshot.own_avatar_id)

    async def _snapshot_fields(
        self,
        account_id: UUID,
        entries: Sequence[DirectEntry | SnapshotEntry],
        known: dict[UUID, tuple[UUID, int, int]],
        cached_previews: set[UUID],
    ) -> _SnapshotFields:
        with self.inbox_stage("avatars"):
            ids = {e.peer_id for e in entries if e.peer_id is not None}
            avatars = (
                await self.media.avatars(
                    ids | {account_id},
                    {e.chat_id for e in entries if not e.peer_id and not e.saved},
                )
                if self.media
                else {}
            )
        reuse_counts: set[UUID] = set()
        reuse_previews: set[UUID] = set()
        with self.inbox_stage("previews"):
            misses: dict[UUID, int] = {}
            hits: dict[UUID, int] = {}
            for entry in entries:
                mid = entry.membership_id
                version = (entry.chat_id, entry.last_event_seq, entry.last_read_seq)
                if known.get(mid) != version:
                    misses[entry.chat_id] = entry.last_read_seq
                    continue
                reuse_counts.add(mid)
                # The last group author must come from the current snapshot,
                # never from a caller-supplied profile or sender identifier.
                if (entry.peer_id or entry.saved) and mid in cached_previews:
                    reuse_previews.add(mid)
                else:
                    hits[entry.chat_id] = entry.last_read_seq
            previews = await self.previews.previews(account_id, misses) if misses else {}
            if hits:
                previews.update(
                    await self.previews.previews(account_id, hits, include_unread=False)
                )
        with self.inbox_stage("profiles"):
            ids.update(
                previews[e.chat_id].message.sender_id
                for e in entries
                if not e.saved and e.peer_id is None and e.chat_id in previews
            )
            peers = await self.profiles.profiles(ids) if entries else {}
        return _SnapshotFields(avatars, peers, previews, reuse_counts, reuse_previews)

    async def snapshot(
        self, account_id: UUID, known: dict[UUID, tuple[UUID, int, int]]
    ) -> ChatSnapshot:
        """Only skip counts, never infer visibility or card contents from supplied versions."""
        async with self.uow.transaction(snapshot=True):
            with self.inbox_stage("entries"):
                entries = await self.repository.entries(account_id)
            fields = await self._snapshot_fields(account_id, entries, known, set())
            with self.inbox_stage("items"):
                items = []
                for entry in entries:
                    peer, preview = fields.current(entry)
                    items.append(
                        replace(
                            _item(entry, peer, preview),
                            avatar_id=fields.avatars.get(entry.peer_id or entry.chat_id),
                        )
                    )
                reuse = tuple(
                    e.membership_id for e in entries if e.membership_id in fields.reuse_counts
                )
        return ChatSnapshot(account_id, len(entries), items, fields.avatars.get(account_id), reuse)

    async def snapshot_v2(
        self, account_id: UUID, known: dict[UUID, tuple[UUID, int, int]], previews: set[UUID]
    ) -> ChatSnapshotV2:
        """Return every current membership. Only counts and raw previews can be reused."""
        async with self.uow.transaction(snapshot=True):
            with self.inbox_stage("entries"):
                entries = await self.repository.snapshot_entries(account_id)
            fields = await self._snapshot_fields(account_id, entries, known, previews)
            with self.inbox_stage("items"):
                items = []
                for entry in entries:
                    peer, preview = fields.current(entry)
                    mid = entry.membership_id
                    count = preview.unread_count if preview and not entry.saved else 0
                    message = preview.message if preview else None
                    items.append(
                        SnapshotRow(
                            entry=entry,
                            peer=peer,
                            avatar_id=fields.avatars.get(entry.peer_id or entry.chat_id),
                            unread_count=None if mid in fields.reuse_counts else count,
                            last_message="reuse" if mid in fields.reuse_previews else message,
                        )
                    )
        return ChatSnapshotV2(2, account_id, len(entries), items, fields.avatars.get(account_id))

    async def mark_read(
        self, account_id: UUID, chat_id: UUID, membership_id: UUID, last_read_seq: int
    ) -> ReadState:
        async with self.uow.transaction(snapshot=False):
            # Serialize with sends so the count and event watermark describe the same snapshot.
            access = await self.authorize(account_id, chat_id, membership_id, write=True)
            if (
                not 0 < last_read_seq <= access.last_event_seq
                or not await self.previews.has_message(chat_id, last_read_seq)
            ):
                raise AppError("invalid_read_position", 422)
            position, changed = await self.repository.read_through(membership_id, last_read_seq)
            previews = await self.previews.previews(account_id, {chat_id: position})
            if changed:
                affected = {account_id}
                if not access.blocked and not access.saved:
                    spans = await self.previews.receipt_spans(
                        chat_id, account_id, access.last_read_seq, position
                    )
                    affected.update(await self.repository.record_receipts(chat_id, spans))
                await self.changes.users_changed(affected)
            return ReadState(
                membership_id, position, previews[chat_id].unread_count, access.last_event_seq
            )

    async def authorize(
        self, account_id: UUID, chat_id: UUID, membership_id: UUID | None, *, write: bool
    ) -> Access:
        if write and membership_id is None:
            raise AppError("membership_required", 422)
        access = await self.repository.access(account_id, chat_id, lock=write)
        if access is None:
            raise AppError("chat_not_found", 404)
        if membership_id is not None and membership_id != access.membership_id:
            raise AppError("stale_membership", 409)
        return access

    async def readers(self, chat_id: UUID) -> set[UUID]:
        return await self.repository.readers(chat_id)

    async def typing_peer(
        self, account_id: UUID, chat_id: UUID, membership_id: UUID
    ) -> UUID | None:
        return await self.repository.typing_peer(account_id, chat_id, membership_id)

    async def presence_peers(self, account_id: UUID) -> dict[UUID, UUID]:
        return await self.repository.presence_peers(account_id)

    async def avatar_viewers(self, account_id: UUID) -> set[UUID]:
        return await self.repository.avatar_viewers(account_id)

    async def roles(self, chat_id: UUID) -> dict[UUID, str]:
        return await self.repository.roles(chat_id)

    async def change(self, chat_id: UUID) -> int:
        return await self.repository.advance(chat_id)

    async def advance(self, chat_id: UUID) -> int:
        await self.repository.reveal(chat_id)
        return await self.repository.advance(chat_id)


def _item(entry: DirectEntry, peer: Peer | None, preview: ChatPreview | None) -> ChatItem:
    return chat_item(
        entry,
        peer,
        None,
        preview.message if preview else None,
        preview.unread_count if preview else 0,
    )

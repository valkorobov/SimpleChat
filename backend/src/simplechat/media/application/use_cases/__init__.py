import asyncio
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from simplechat.media.application.ports.inbound import Download, Grant, Upload
from simplechat.media.application.ports.outbound import Asset, MediaStore, Objects, Permissions
from simplechat.media.domain import ACTIVE, FILE_MIME, LIMITS, VOICE_TYPES, FileInfo, Purpose
from simplechat.shared.errors import AppError
from simplechat.shared.ports import Clock, Ids, UnitOfWork

DAY = timedelta(days=1)


@dataclass
class MediaService:
    uow: UnitOfWork
    store: MediaStore
    objects: Objects | None
    permissions: Permissions
    clock: Clock
    ids: Ids

    def storage(self) -> Objects:
        if not self.objects:
            raise AppError("storage_unavailable", 503)
        return self.objects

    async def start(
        self,
        actor: UUID,
        chat: UUID | None,
        mid: UUID | None,
        kind: Purpose,
        name: str,
        mime: str,
        size: int,
    ) -> Grant:
        if not 0 < size <= LIMITS[kind]:
            raise AppError("invalid_size", 422)
        if (
            not name.strip()
            or name.strip() in (".", "..")
            or any(
                ord(c) < 32
                or "\x7f" <= c <= "\x9f"
                or "\u2028" <= c <= "\u202e"
                or "\u2066" <= c <= "\u2069"
                or c in "/\\\u061c\u200e\u200f"
                for c in name
            )
        ):
            raise AppError("invalid_filename", 422)
        if kind == "voice":
            suffix = VOICE_TYPES.get(mime.lower())
            if not suffix or not name.lower().endswith(suffix):
                raise AppError("unsupported_type", 422)
            # Only the normalized file's neutral name is ever exposed.
            name = "voice.m4a"
        if chat is None and (mid or kind != "avatar"):
            raise AppError("invalid_target", 422)
        async with self.uow.transaction():
            if chat:
                await self.permissions.check(actor, chat, mid, write=True, avatar=kind == "avatar")
            store = self.storage()
            now = self.clock.now()
            asset, upload = self.ids.new(), self.ids.new()
            url, headers = store.presign(f"incoming/{upload}")
            await self.store.create(
                asset,
                upload,
                actor,
                chat,
                mid,
                name,
                kind,
                FILE_MIME if kind == "file" else mime.lower(),
                size,
                now,
            )
            return Grant(upload, asset, "pending", now + timedelta(minutes=10), url, headers)

    async def _owned(self, actor: UUID, upload: UUID, mid: UUID | None, *, lock: bool) -> Asset:
        row = await self.store.lookup(upload=upload)
        if not row or row.owner_id != actor or row.forward_key:
            raise AppError("upload_not_found", 404)
        if row.chat_id:
            await self.permissions.check(
                actor, row.chat_id, mid, write=lock, avatar=row.kind == "avatar"
            )
            if mid and mid != row.membership_id:
                raise AppError("stale_membership", 409)
        if lock:
            row = await self.store.lookup(upload=upload, lock=True)
            if not row:
                raise AppError("upload_not_found", 404)
        return row

    def _status(self, row: Asset) -> Upload:
        if (
            row.status in {"pending", "ready", "processing"}
            and self.clock.now() >= row.created_at + DAY
        ):
            return Upload(row.upload_id, row.id, "expired")
        return Upload(row.upload_id, row.id, row.status, row.reason)

    async def status(
        self, actor: UUID, upload: UUID, mid: UUID | None, *, complete: bool = False
    ) -> Upload:
        async with self.uow.transaction(snapshot=True):
            row = await self._owned(actor, upload, mid, lock=False)
            state = self._status(row)
            if not complete or state.status != "pending":
                return state
        try:
            size = await asyncio.to_thread(self.storage().size, f"incoming/{upload}")
        except Exception as e:
            raise AppError("storage_unavailable", 503) from e
        async with self.uow.transaction():
            row = await self._owned(actor, upload, mid, lock=True)
            if self._status(row).status == "pending":
                if size is None:
                    raise AppError("upload_missing", 409)
                if size != row.size:
                    row.status = "rejected"
                    row.reason = "size_mismatch"
                else:
                    row.status = "processing"
            return self._status(row)

    async def cancel(self, actor: UUID, upload: UUID, mid: UUID | None) -> None:
        async with self.uow.transaction():
            row = await self._owned(actor, upload, mid, lock=True)
            if row.status == "attached":
                raise AppError("already_attached", 409)
            if row.status in {"pending", "ready", "processing"}:
                row.status = "cancelled"
                row.available_at = self.clock.now()

    async def _bind(
        self, asset: UUID, actor: UUID, chat: UUID | None, mid: UUID | None, kind: str
    ) -> Asset:
        row = await self.store.lookup(identifier=asset, lock=True)
        if (
            not row
            or row.forward_key
            or (row.owner_id, row.chat_id, row.kind) != (actor, chat, kind)
        ):
            raise AppError("asset_not_found", 404)
        if row.membership_id != mid:
            raise AppError("stale_membership", 409)
        if self._status(row).status != "ready":
            raise AppError("asset_not_ready", 409)
        row.status = "attached"
        return row

    async def attach(
        self, asset: UUID, actor: UUID, chat: UUID, mid: UUID, kind: str, message: UUID
    ) -> None:
        row = await self._bind(asset, actor, chat, mid, kind)
        row.message_id = message

    async def release(self, asset: UUID) -> None:
        row = await self.store.lookup(identifier=asset, lock=True)
        if row:
            row.status = "expired"
            row.available_at = self.clock.now()

    def active(self, sticker: str) -> bool:
        return sticker in ACTIVE

    async def files(self, ids: set[UUID]) -> dict[UUID, FileInfo]:
        return await self.store.files(ids)

    async def avatars(self, people: set[UUID], chats: set[UUID]) -> dict[UUID, UUID]:
        return await self.store.avatars(people, chats)

    async def set_avatar(
        self, actor: UUID, chat: UUID | None, mid: UUID | None, asset: UUID | None
    ) -> None:
        async with self.uow.transaction():
            if chat:
                await self.permissions.check(actor, chat, mid, write=True, avatar=True)
            old = await self.store.avatar(chat, actor, lock=True)
            if old:
                if old.id == asset:
                    return
                old.status = "expired"
                old.available_at = self.clock.now()
                await self.store.flush()
            elif asset is None:
                return
            if asset is not None:
                await self._bind(asset, actor, chat, mid, "avatar")
            await self.permissions.avatar_changed(actor, chat)

    async def download(
        self,
        actor: UUID,
        *,
        message: UUID | None = None,
        chat: UUID | None = None,
        account: UUID | None = None,
        preview: bool = False,
    ) -> Download:
        async with self.uow.transaction(snapshot=True):
            row = (
                await self.store.lookup(message=message)
                if message
                else await self.store.avatar(chat, account)
            )
            if (
                not row
                or row.status != "attached"
                or not row.content_type
                or not row.content_size
                or (preview and not row.has_preview)
            ):
                raise AppError("attachment_not_found", 404)
            if row.chat_id:
                await self.permissions.check(
                    actor, row.chat_id, None, write=False, avatar=not message
                )
            key = f"objects/{row.id}/" + ("preview" if preview else "content")
            return Download(
                key,
                row.name,
                "image/jpeg" if preview else row.content_type,
                row.content_size,
                row.kind,
                preview,
            )

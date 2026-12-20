from datetime import datetime
from typing import Protocol
from uuid import UUID

from simplechat.media.domain import FileInfo, Purpose, Status


class Asset(Protocol):
    id: UUID
    upload_id: UUID
    owner_id: UUID
    chat_id: UUID | None
    membership_id: UUID | None
    message_id: UUID | None
    kind: Purpose
    status: Status
    created_at: datetime
    available_at: datetime
    size: int
    reason: str | None
    has_preview: bool
    content_type: str | None
    content_size: int | None
    name: str


class MediaStore(Protocol):
    async def create(
        self,
        identifier: UUID,
        upload: UUID,
        actor: UUID,
        chat: UUID | None,
        mid: UUID | None,
        name: str,
        kind: Purpose,
        mime: str,
        size: int,
        now: datetime,
    ) -> None: ...
    async def lookup(
        self,
        *,
        upload: UUID | None = None,
        identifier: UUID | None = None,
        message: UUID | None = None,
        lock: bool = False,
    ) -> Asset | None: ...
    async def avatar(
        self, chat: UUID | None, account: UUID | None, lock: bool = False
    ) -> Asset | None: ...
    async def files(self, ids: set[UUID]) -> dict[UUID, FileInfo]: ...
    async def avatars(self, people: set[UUID], chats: set[UUID]) -> dict[UUID, UUID]: ...
    async def flush(self) -> None: ...


class Objects(Protocol):
    def presign(self, key: str) -> tuple[str, dict[str, str]]: ...
    def size(self, key: str) -> int | None: ...
    def get(self, key: str, limit: int) -> bytes: ...
    def read(self, key: str, start: int, end: int) -> bytes: ...


class Permissions(Protocol):
    async def check(
        self, actor: UUID, chat: UUID, mid: UUID | None, *, write: bool, avatar: bool = False
    ) -> None: ...
    async def avatar_changed(self, actor: UUID, chat: UUID | None) -> None: ...

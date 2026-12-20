from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from simplechat.media.domain import FileInfo, Purpose, Status


@dataclass(frozen=True)
class Upload:
    upload_id: UUID
    asset_id: UUID
    status: Status
    reason: str | None = None


@dataclass(frozen=True)
class Grant:
    upload_id: UUID
    asset_id: UUID
    status: Status
    expires_at: datetime
    put_url: str
    headers: dict[str, str]


@dataclass(frozen=True)
class Download:
    key: str
    name: str
    mime: str
    size: int
    kind: Purpose
    preview: bool


class Assets(Protocol):
    async def attach(
        self, asset: UUID, actor: UUID, chat: UUID, mid: UUID, kind: str, message: UUID
    ) -> None: ...
    async def release(self, asset: UUID) -> None: ...
    async def files(self, ids: set[UUID]) -> dict[UUID, FileInfo]: ...
    async def avatars(self, people: set[UUID], chats: set[UUID]) -> dict[UUID, UUID]: ...
    def active(self, sticker: str) -> bool: ...

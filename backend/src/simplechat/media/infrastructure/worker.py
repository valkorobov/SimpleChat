"""Database-backed processing jobs. No chat or database lock is held during I/O."""

from hashlib import sha256
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from simplechat.media.domain import Purpose

from .processing import Processed, Rejected, process
from .storage import Storage

type Database = async_sessionmaker[AsyncSession]


class ProcessCommand(BaseModel):
    id: UUID
    upload_id: UUID
    size: int = Field(strict=True, gt=0, le=104857600)
    kind: Purpose
    mime: str = Field(max_length=128)
    suffix: str = Field(pattern=r"^([.][a-z0-9]{2,4})?$")

    @property
    def name(self) -> str:
        return "upload" + self.suffix


def prepare(storage: Storage, row: ProcessCommand) -> tuple[Processed, str]:
    data = storage.get(f"incoming/{row.upload_id}", row.size)
    if len(data) != row.size:
        raise Rejected("size_mismatch")
    # Keep a private immutable input for retries, never process a client-writable URL.
    frozen = f"objects/{row.id}/source"
    storage.put(frozen, data, "application/octet-stream")
    result = process(data, row.kind, row.name, row.mime)
    storage.put(f"objects/{row.id}/content", result.content, result.mime)
    if result.preview:
        storage.put(f"objects/{row.id}/preview", result.preview, "image/jpeg")
    storage.remove(frozen)
    return result, sha256(data).hexdigest()

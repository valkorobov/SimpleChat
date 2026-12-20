from dataclasses import dataclass
from typing import Literal
from uuid import UUID

type Purpose = Literal["photo", "video", "file", "avatar"]
FILE_MIME = "application/octet-stream"
MIB = 1024**2
LIMITS = {"photo": 20 * MIB, "video": 100 * MIB, "file": 100 * MIB, "avatar": 5 * MIB}
type Status = Literal[
    "pending", "processing", "ready", "attached", "rejected", "cancelled", "expired"
]


@dataclass(frozen=True)
class Sticker:
    sticker_id: str
    label: str
    symbol: str


STICKERS = (
    Sticker("sun", "Солнечного дня", "☀️"),
    Sticker("love", "Люблю", "😍"),
    Sticker("moon", "Спокойной ночи", "😴"),
    Sticker("wink", "Подмигиваю", "😉"),
    Sticker("cheer", "Ура", "🥳"),
    Sticker("surprise", "Ого", "😮"),
)
# Retired images stay addressable for old messages, independently of the active pack.
CATALOG = {item.sticker_id: item for item in STICKERS}
ACTIVE = frozenset(CATALOG)


@dataclass(frozen=True)
class FileInfo:
    asset_id: UUID
    name: str
    mime: str
    size: int
    has_preview: bool
    width: int | None
    height: int | None
    duration: float | None

from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

type Target = Literal["message", "chat", "account"]


@dataclass(frozen=True, slots=True)
class File:
    key: str
    name: str
    mime: str
    size: int
    kind: Literal["avatar", "photo", "video", "file", "voice"]
    preview: bool


class Resolve(Protocol):
    async def __call__(
        self, actor: UUID, target: Target, identifier: UUID, preview: bool
    ) -> File: ...


class Body(Protocol):
    def read(self, size: int) -> bytes: ...
    def close(self) -> None: ...


class Objects(Protocol):
    def open_stream(self, key: str, interval: tuple[int, int] | None) -> tuple[Body, int]: ...

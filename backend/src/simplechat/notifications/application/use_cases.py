"""A device token is an address. Only the authenticated session identifies the owner."""

from typing import Protocol
from uuid import UUID

from simplechat.shared.errors import AppError
from simplechat.shared.ports import UnitOfWork


class Principal(Protocol):
    @property
    def account_id(self) -> UUID: ...
    @property
    def session_id(self) -> UUID: ...
    @property
    def generation(self) -> int: ...
    @property
    def client(self) -> str: ...


class PushStore(Protocol):
    async def bind(self, principal: Principal, token: bytes | None) -> None: ...


class NotificationService:
    def __init__(self, uow: UnitOfWork, store: PushStore, *, enabled: bool) -> None:
        self.uow = uow
        self.store = store
        self.enabled = enabled

    async def bind(self, principal: Principal, token: str | None) -> None:
        if principal.client != "ios":
            raise AppError("forbidden", 403)
        if token is not None and not self.enabled:
            raise AppError("push_unavailable", 503)
        async with self.uow.transaction():
            await self.store.bind(principal, bytes.fromhex(token) if token is not None else None)

"""A device token is an address. Only the authenticated session identifies the owner."""

from dataclasses import dataclass, field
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


@dataclass(frozen=True, slots=True)
class PreviewSettings:
    """A missing key opts out of details. A missing settings object is a legacy client."""

    version: int
    public_key: bytes | None = field(repr=False)


class PushStore(Protocol):
    async def bind(
        self, principal: Principal, token: bytes | None, preview: PreviewSettings | None = None
    ) -> None: ...

    async def bind_voip(
        self,
        principal: Principal,
        token: bytes | None,
        device_secret: bytes | None,
        *,
        token_pending: bool,
    ) -> None: ...


class NotificationService:
    def __init__(self, uow: UnitOfWork, store: PushStore, *, enabled: bool) -> None:
        self.uow = uow
        self.store = store
        self.enabled = enabled

    def _check_device(self, principal: Principal, token: str | None) -> None:
        if principal.client != "ios":
            raise AppError("forbidden", 403)
        if token is not None and not self.enabled:
            raise AppError("push_unavailable", 503)

    async def bind(
        self, principal: Principal, token: str | None, preview: PreviewSettings | None = None
    ) -> None:
        self._check_device(principal, token)
        async with self.uow.transaction():
            await self.store.bind(
                principal, bytes.fromhex(token) if token is not None else None, preview
            )

    async def bind_voip(
        self,
        principal: Principal,
        token: str | None,
        device_secret: str | None,
        *,
        token_pending: bool = False,
    ) -> None:
        # A foreground-only client can still bind its credential without a token.
        self._check_device(principal, token)
        async with self.uow.transaction():
            await self.store.bind_voip(
                principal,
                bytes.fromhex(token) if token is not None else None,
                bytes.fromhex(device_secret) if device_secret is not None else None,
                token_pending=token_pending,
            )

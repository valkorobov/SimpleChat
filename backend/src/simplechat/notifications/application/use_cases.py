"""A device token is an address. Only the authenticated session identifies the owner."""

from dataclasses import dataclass, field
from typing import Literal, Protocol
from uuid import UUID

from simplechat.notifications.application.web import WebPolicy, WebSubscription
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


type WebMode = Literal["hidden", "full"]


@dataclass(frozen=True, slots=True)
class WebSettings:
    subscription: WebSubscription = field(repr=False)
    key_id: str
    mode: WebMode


@dataclass(frozen=True, slots=True)
class WebBinding:
    binding_id: str
    key_id: str
    mode: WebMode


@dataclass(frozen=True, slots=True)
class VapidKey:
    key_id: str
    public_key: str


@dataclass(frozen=True, slots=True)
class WebPushStatus:
    available: bool
    revision: str
    vapid: VapidKey | None
    binding: WebBinding | None


class PushStore(Protocol):
    async def web_binding(self, principal: Principal) -> tuple[str, WebBinding | None]: ...

    async def bind_web(
        self, principal: Principal, revision: str, settings: WebSettings | None, active_key: str
    ) -> tuple[str, WebBinding | None]: ...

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
    def __init__(
        self, uow: UnitOfWork, store: PushStore, *, enabled: bool, web: WebPolicy = WebPolicy()
    ) -> None:
        self.uow = uow
        self.store = store
        self.enabled = enabled
        self.web = web

    def _web_key(self, principal: Principal) -> VapidKey | None:
        if principal.client != "web":
            raise AppError("forbidden", 403)
        if not self.web.allows(principal.account_id):
            return None
        return VapidKey(self.web.key_id, self.web.public_key)

    async def web_status(self, principal: Principal) -> WebPushStatus:
        key = self._web_key(principal)
        async with self.uow.transaction():
            revision, binding = await self.store.web_binding(principal)
        return WebPushStatus(key is not None, revision, key, binding)

    async def bind_web(
        self, principal: Principal, revision: str, settings: WebSettings | None
    ) -> WebPushStatus:
        key = self._web_key(principal)
        if settings is not None and key is None:
            raise AppError("push_unavailable", 503)
        async with self.uow.transaction():
            revision, binding = await self.store.bind_web(
                principal, revision, settings, self.web.key_id
            )
        return WebPushStatus(key is not None, revision, key, binding)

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

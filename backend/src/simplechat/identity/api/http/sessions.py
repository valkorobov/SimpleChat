"""Session HTTP transport. Cookie credentials never cross into the native flow."""

import re
from collections.abc import Callable, Coroutine
from ipaddress import ip_address
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from simplechat.identity.application.ports.inbound import Accounts, Profile, ProfileService
from simplechat.identity.application.ports.inbound.sessions import Pair, SessionList, Sessions
from simplechat.identity.application.use_cases.factors import FactorService
from simplechat.identity.domain.approvals import Pending
from simplechat.identity.domain.sessions import (
    ACCESS_TTL,
    INACTIVITY,
    Client,
    DeviceInfo,
    Session,
)
from simplechat.shared.errors import AppError

ACCESS = "__Host-sc-access"
REFRESH = "__Secure-sc-refresh"
REFRESH_PATH = "/v1/sessions/refresh"

SessionHeader = Annotated[UUID | None, Header(alias="X-Session-Id")]
ClientHeader = Annotated[Client, Header(alias="X-SimpleChat-Client")]


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    login: str = Field(max_length=128, repr=False)
    password: str = Field(max_length=128, repr=False)


class Login(Credentials):
    totp: str | None = Field(default=None, max_length=6, repr=False)


class Registration(Credentials):
    invite_id: Annotated[UUID, Field(strict=False)] | None = None
    code: str = Field(max_length=128, repr=False)
    username: str = Field(max_length=33)
    display_name: str = Field(max_length=80)


class RefreshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    refresh_request_id: UUID
    refresh_token: str | None = Field(default=None, max_length=128, repr=False, strict=True)


class CurrentSession(BaseModel):
    session_id: UUID
    profile: Profile


class IssuedSession(CurrentSession):
    access_token: str | None = Field(default=None, repr=False)
    refresh_token: str | None = Field(default=None, repr=False)


class Ticket(BaseModel):
    ticket: str = Field(repr=False)


def _peer_ip(request: Request) -> str | None:
    # Only the ASGI server may interpret forwarding headers from trusted proxies.
    if request.client is None:
        return None
    try:
        return str(ip_address(request.client.host.partition("%")[0]))
    except ValueError:
        return None


def _hint(value: str | None, limit: int) -> str | None:
    if value and len(value) <= limit and value.isascii() and value.isprintable():
        return " ".join(value.split()) or None
    return None


def _browser(agent: str, ip: str | None) -> DeviceInfo:
    # Keep only coarse labels, never an arbitrary raw User-Agent string.
    os = None
    for token, label in (
        ("iPhone", "iOS"),
        ("iPad", "iPadOS"),
        ("Android", "Android"),
        ("Windows", "Windows"),
        ("Macintosh", "macOS"),
        ("CrOS", "ChromeOS"),
        ("Linux", "Linux"),
    ):
        if token in agent:
            os = label
            break
    for product, label in (
        ("Edg(?:A|iOS)?", "Edge"),
        ("OPR", "Opera"),
        ("(?:Firefox|FxiOS)", "Firefox"),
        ("(?:Chrome|CriOS)", "Chrome"),
        ("Version", "Safari"),
    ):
        match = re.search(rf"\b{product}/([0-9][0-9.]{{0,31}})", agent)
        if match and (label != "Safari" or "Safari/" in agent):
            return DeviceInfo(label, os, match[1], ip)
    return DeviceInfo("Браузер", os, None, ip)


def _check_transport(request: Request, web_origin: str, client: Client) -> None:
    origins = request.headers.getlist("origin")
    if request.headers.getlist("x-simplechat-client") != [client]:
        raise AppError("invalid_client", 400)
    if client == "ios":
        # No browser-origin request can switch to a JSON token response.
        if (
            origins
            or "sec-fetch-site" in request.headers
            or ACCESS in request.cookies
            or REFRESH in request.cookies
        ):
            raise AppError("invalid_client", 403)
        return
    if "authorization" in request.headers:
        raise AppError("invalid_client", 403)
    if origins and origins != [web_origin]:
        raise AppError("invalid_origin", 403)
    if request.method not in {"GET", "HEAD"}:
        if not origins:
            raise AppError("invalid_origin", 403)
        if request.headers.getlist("x-csrf-protection") != ["1"]:
            raise AppError("invalid_csrf", 403)


def _access(request: Request, client: Client) -> str:
    if client == "web":
        token = request.cookies.get(ACCESS)
    else:
        values = request.headers.getlist("authorization")
        if len(values) != 1:
            raise AppError("invalid_session", 401)
        scheme, _, token = values[0].partition(" ")
        if scheme.lower() != "bearer":
            raise AppError("invalid_session", 401)
    if not token or len(token) > 128:
        raise AppError("invalid_session", 401)
    return token


def _issue(response: Response, client: Client, pair: Pair, profile: Profile) -> IssuedSession:
    if client == "ios":
        return IssuedSession(
            session_id=pair.session_id,
            profile=profile,
            access_token=pair.access_token,
            refresh_token=pair.refresh_token,
        )
    response.set_cookie(
        ACCESS,
        pair.access_token,
        path="/",
        max_age=int(ACCESS_TTL.total_seconds()),
        secure=True,
        httponly=True,
        samesite="lax",
    )
    # Activity can occur until access expires, even without another rotation.
    response.set_cookie(
        REFRESH,
        pair.refresh_token,
        path=REFRESH_PATH,
        max_age=int((INACTIVITY + ACCESS_TTL).total_seconds()),
        secure=True,
        httponly=True,
        samesite="lax",
    )
    return IssuedSession(session_id=pair.session_id, profile=profile)


def make_current(
    get_sessions: Callable[..., object],
    web_origin: str,
    *,
    restoring: bool = False,
    allow_activity: bool = True,
) -> Callable[..., Coroutine[Any, Any, Session]]:
    async def current(
        request: Request,
        client: ClientHeader,
        sessions: Sessions = Depends(get_sessions),
        expected_id: SessionHeader = None,
    ) -> Session:
        _check_transport(request, web_origin, client)
        token = _access(request, client)
        if len(request.headers.getlist("x-session-id")) > 1:
            raise AppError("invalid_session", 401)
        if expected_id is None and not restoring:
            raise AppError("session_id_required", 400)
        active = allow_activity and request.headers.get("x-user-activity") == "1"
        return await sessions.resolve(
            token, client, activity=active, expected_id=expected_id, ip=_peer_ip(request)
        )

    return current


def make_router(
    get_accounts: Callable[..., object],
    get_factors: Callable[..., object],
    get_sessions: Callable[..., object],
    get_current: Callable[..., object],
    web_origin: str,
    failed: Callable[[str], Coroutine[Any, Any, None]],
) -> APIRouter:
    router = APIRouter(tags=["sessions"])

    restore = make_current(get_sessions, web_origin, restoring=True)
    socket = make_current(get_sessions, web_origin, allow_activity=False)

    async def checked_client(request: Request, client: ClientHeader) -> Client:
        _check_transport(request, web_origin, client)
        return client

    async def device_info(
        request: Request,
        client: Client = Depends(checked_client),
        x_device_name: str | None = Header(default=None),
        x_device_os: str | None = Header(default=None),
        x_app_version: str | None = Header(default=None),
    ) -> DeviceInfo:
        ip = _peer_ip(request)
        if client == "web":
            return _browser(request.headers.get("user-agent", "")[:512], ip)
        return DeviceInfo(
            _hint(x_device_name, 80) or "iPhone",
            _hint(x_device_os, 64) or "iOS",
            _hint(x_app_version, 32),
            ip,
        )

    from simplechat.identity.api.http.factors import make_router as factor_router

    router.include_router(factor_router(get_factors, get_current, checked_client, device_info))

    @router.post("/registrations", status_code=201, response_model_exclude_none=True)
    async def register(
        data: Registration,
        response: Response,
        client: Client = Depends(checked_client),
        device: DeviceInfo = Depends(device_info),
        accounts: Accounts = Depends(get_accounts),
        sessions: Sessions = Depends(get_sessions),
    ) -> IssuedSession:
        profile = await accounts.register(
            data.code, data.login, data.password, data.username, data.display_name, data.invite_id
        )
        pair = await sessions.create(profile.account_id, client, device=device, registration=True)
        return _issue(response, client, pair, profile)

    @router.post("/sessions", response_model_exclude_none=True)
    async def login(
        data: Login,
        response: Response,
        client: Client = Depends(checked_client),
        device: DeviceInfo = Depends(device_info),
        factors: FactorService = Depends(get_factors),
    ) -> IssuedSession | Pending:
        try:
            pair = await factors.password_login(
                data.login, data.password, data.totp, client, device
            )
        except AppError as error:
            if error.code in {"invalid_credentials", "invalid_totp"}:
                await failed(data.login)
            raise
        if isinstance(pair, Pending):
            return pair
        return _issue(response, client, pair, await factors.accounts.me(pair.account_id))

    @router.post("/sessions/refresh", response_model_exclude_none=True)
    async def refresh(
        request: Request,
        data: RefreshRequest,
        response: Response,
        client: Client = Depends(checked_client),
        profiles: ProfileService = Depends(get_accounts),
        sessions: Sessions = Depends(get_sessions),
        expected_id: SessionHeader = None,
    ) -> IssuedSession:
        if client == "web" and data.refresh_token is not None:
            raise AppError("invalid_client", 400)
        token = request.cookies.get(REFRESH) if client == "web" else data.refresh_token
        if not token or len(token) > 128 or len(request.headers.getlist("x-session-id")) > 1:
            raise AppError("invalid_session", 401)
        pair = await sessions.refresh(
            token, client, data.refresh_request_id, expected_id=expected_id, ip=_peer_ip(request)
        )
        return _issue(response, client, pair, await profiles.me(pair.account_id))

    @router.get("/sessions/current")
    async def current_session(
        session: Session = Depends(restore),
        profiles: ProfileService = Depends(get_accounts),
    ) -> CurrentSession:
        return CurrentSession(
            session_id=session.session_id, profile=await profiles.me(session.account_id)
        )

    @router.get("/sessions")
    async def devices(
        session: Session = Depends(get_current),
        sessions: Sessions = Depends(get_sessions),
    ) -> SessionList:
        return await sessions.devices(session)

    @router.delete("/sessions/others", status_code=204)
    async def logout_others(
        session: Session = Depends(get_current),
        sessions: Sessions = Depends(get_sessions),
    ) -> None:
        await sessions.revoke(session, None)

    @router.delete("/sessions/{session_id}", status_code=204)
    async def logout(
        session_id: UUID,
        request: Request,
        response: Response,
        session: Session = Depends(get_current),
        sessions: Sessions = Depends(get_sessions),
    ) -> None:
        await sessions.revoke(session, session_id, ip=_peer_ip(request))
        if session.client == "web" and session_id == session.session_id:
            for key, path in ((ACCESS, "/"), (REFRESH, REFRESH_PATH)):
                response.delete_cookie(key, path=path, secure=True, httponly=True, samesite="lax")

    @router.post("/sessions/ws-tickets")
    async def ws_ticket(
        session: Session = Depends(socket),
        sessions: Sessions = Depends(get_sessions),
    ) -> Ticket:
        return Ticket(ticket=await sessions.ticket(session))

    return router


def make_viewer(
    get_sessions: Callable[..., object], web_origin: str
) -> Callable[..., Coroutine[Any, Any, UUID]]:
    """Browser video elements cannot set custom request headers for Range requests."""

    async def viewer(
        request: Request,
        sessions: Sessions = Depends(get_sessions),
        playback_session: UUID | None = None,
        client: Annotated[Client | None, Header(alias="X-SimpleChat-Client")] = None,
        expected_id: SessionHeader = None,
    ) -> UUID:
        if playback_session is not None:
            if (
                client
                or expected_id
                or request.headers.get("sec-fetch-site") != "same-origin"
                or request.headers.get("sec-fetch-dest") != "video"
                or request.headers.get("origin", web_origin) != web_origin
                or "authorization" in request.headers
            ):
                raise AppError("invalid_client", 403)
            client = "web"
            expected_id = playback_session
        elif client and expected_id and len(request.headers.getlist("x-session-id")) == 1:
            _check_transport(request, web_origin, client)
        else:
            raise AppError("session_id_required", 400)
        session = await sessions.resolve(
            _access(request, client),
            client,
            activity=False,
            expected_id=expected_id,
            ip=_peer_ip(request),
        )
        return session.account_id

    return viewer

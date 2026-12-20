from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

from fastapi import Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.middleware.base import RequestResponseEndpoint

from simplechat.bootstrap.limits import RateLimited, RequestLimits
from simplechat.bootstrap.maintenance import maintenance
from simplechat.bootstrap.services import Services
from simplechat.bootstrap.settings import Settings
from simplechat.conversations.api import http as conversations
from simplechat.conversations.api.http import groups
from simplechat.conversations.application.use_cases import ConversationService
from simplechat.conversations.application.use_cases.groups import GroupService
from simplechat.identity.api import http as identity
from simplechat.identity.api.http import approvals, recovery, security, sessions
from simplechat.identity.application.use_cases import AccountService
from simplechat.identity.application.use_cases.approvals import ApprovalService
from simplechat.identity.application.use_cases.factors import FactorService
from simplechat.identity.application.use_cases.recovery import RecoveryService
from simplechat.identity.application.use_cases.security import SecurityService
from simplechat.identity.application.use_cases.sessions import SessionService
from simplechat.identity.domain.sessions import Session
from simplechat.media.api import http as media
from simplechat.media.application.use_cases import MediaService
from simplechat.media.infrastructure.storage import Storage
from simplechat.messaging.api import http as messaging
from simplechat.messaging.application.use_cases import MessagingService
from simplechat.notifications.api import http as notifications
from simplechat.notifications.application.use_cases import NotificationService
from simplechat.notifications.infrastructure.apns import APNs
from simplechat.shared.errors import AppError
from simplechat.sync.api import http as sync
from simplechat.sync.infrastructure.integrations import AccessScope, SocketAccessAdapter
from simplechat.sync.infrastructure.runtime import SyncRuntime


def create_app(settings: Settings | None = None) -> FastAPI:
    config = settings or Settings.from_env()
    engine = create_async_engine(config.database_url, pool_pre_ping=True, hide_parameters=True)
    database = async_sessionmaker(engine, expire_on_commit=False)
    storage = Storage.from_env()
    apns = APNs.from_env()
    runtime = SyncRuntime(config.database_url)
    limits = RequestLimits(failure_threshold=config.failed_logins, social_limit=config.social_limit)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            await runtime.start()
            async with maintenance(database, storage, apns, config.refresh_key):
                yield
        finally:
            await runtime.stop()
            await engine.dispose()

    app = FastAPI(title="SimpleChat", version="0.1.0", lifespan=lifespan)

    @app.get("/.well-known/apple-app-site-association", include_in_schema=False)
    async def association() -> dict[str, dict[str, list[str]]]:
        apps = [config.apple_app_id] if config.apple_app_id else []
        return {"webcredentials": {"apps": apps}}

    @app.middleware("http")
    async def private_responses(request: Request, call_next: RequestResponseEndpoint) -> Response:
        response: Response
        try:
            limits.check_peer(
                request.method, request.scope["path"], request.client.host if request.client else ""
            )
        except RateLimited as error:
            response = await app_error(request, error)
        else:
            response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(AppError)
    async def app_error(_: Request, error: AppError) -> JSONResponse:
        response = JSONResponse({"code": error.code}, status_code=error.status)
        if error.status == 429:
            wait = error.retry_after if isinstance(error, RateLimited) else 1
            response.headers["Retry-After"] = str(wait)
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_input(_: Request, error: RequestValidationError) -> JSONResponse:
        # FastAPI's default response includes the rejected input, including secrets.
        return JSONResponse({"code": "invalid_request"}, status_code=422)

    async def graph() -> AsyncIterator[Services]:
        async with database() as session:
            yield Services(session, config, storage, apns)

    @asynccontextmanager
    async def access_scope() -> AsyncIterator[AccessScope]:
        async with database() as session:
            services = Services(session, config, storage, apns)
            yield services.sessions, services.conversations, services.uow

    async def get_notifications(services: Services = Depends(graph)) -> NotificationService:
        return services.notifications

    async def get_accounts(services: Services = Depends(graph)) -> AccountService:
        return services.accounts

    async def get_sessions(services: Services = Depends(graph)) -> SessionService:
        return services.sessions

    async def get_factors(services: Services = Depends(graph)) -> FactorService:
        return services.factors

    async def get_approvals(services: Services = Depends(graph)) -> ApprovalService:
        return services.approvals

    async def get_recovery(services: Services = Depends(graph)) -> RecoveryService:
        return services.recovery

    async def get_security(services: Services = Depends(graph)) -> SecurityService:
        return services.security

    async def get_conversations(services: Services = Depends(graph)) -> ConversationService:
        return services.conversations

    async def get_media(services: Services = Depends(graph)) -> MediaService:
        return services.media

    async def get_groups(services: Services = Depends(graph)) -> GroupService:
        return services.groups

    async def get_messaging(services: Services = Depends(graph)) -> MessagingService:
        return services.messaging

    current = sessions.make_current(get_sessions, config.web_origin)

    async def actor(request: Request, session: Session = Depends(current)) -> UUID:
        limits.check_account(request.scope["path"], session.account_id)
        return session.account_id

    for router in (
        sessions.make_router(
            get_accounts, get_factors, get_sessions, current, config.web_origin, limits.failed
        ),
        notifications.make_router(get_notifications, current),
        security.make_router(get_security, current),
        approvals.make_router(get_approvals, current, config.web_origin),
        recovery.make_router(get_recovery, current, config.web_origin, limits.check_social),
        identity.make_router(get_accounts, actor),
        conversations.make_router(get_conversations, actor),
        media.make_router(get_media, actor, sessions.make_viewer(get_sessions, config.web_origin)),
        groups.make_router(get_groups, actor),
        messaging.make_router(get_messaging, actor),
        messaging.actions_router(get_messaging, actor),
        sync.make_router(runtime, SocketAccessAdapter(access_scope), config.web_origin),
    ):
        app.include_router(router, prefix="/v1")

    return app
